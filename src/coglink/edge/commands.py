"""edge 的三个注册链路子命令：`enroll` / `doctor` / `status`（`12` §4.2、§4.6、§4.7）。

分工：

- `enroll`：POST `/api/v1/edge/enroll`，把 `device.json` 原子写到 `<state_dir>`（0600）；
- `doctor` 检查 `device.json`、center 连通性、设备注册以及 SSH 客户端，
  **注册失败只报不退出**——结论放在 `status` 与 `checks` 里，命令退出码恒为 0；
- `status`：只读，输出掩码后的 `device_code`、连接状态与最近一次错误。

**凭据边界**：`device_secret` 只出现在 `enroll` 的请求体与落盘文件里；
`local_password` 只出现在 `enroll` 的人类可读输出里（设备窗口必须让用户看到它）。
`--json`、`status`、`doctor` 一律不输出任何凭据；`device_code` 只以掩码形式出现。
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import ssl
import stat
import sys
import time
from functools import partial
from pathlib import Path
from typing import NotRequired, TypedDict

import httpx
import websockets
from websockets.exceptions import WebSocketException

from coglink import __version__
from coglink.common.certs import https_verify_for, ssl_context_for
from coglink.common.config import EDGE_TOKEN_PLACEHOLDER, EdgeConfig
from coglink.common.credentials import Secret
from coglink.common.ids import new_request_id
from coglink.common.redact import mask_center_url, mask_center_url_in_text
from coglink.common.time import utc_now_rfc3339
from coglink.edge import putty_resolve, ssh_diag, ssh_resolve
from coglink.edge.state import (
    DEVICE_FILENAME,
    INSTALL_ID_FILENAME,
    PENDING_DEVICE_FILENAME,
    RUNTIME_FILENAME,
    STATE_DIR_MODE,
    DeviceFileDamaged,
    DeviceIdentity,
    DeviceKeyMismatch,
    EnrollmentInProgress,
    StateError,
    backup_device,
    file_mode,
    generate_local_password,
    load_or_create_install_id,
    lock_enrollment,
    lock_initialization,
    mask_device_code,
    migrate_device_file,
    read_device,
    read_runtime,
    write_device,
)
from coglink.protocol.routes import ENROLL_PATH
from coglink.protocol.ws import PROTOCOL_VERSION

__all__ = ["doctor", "enroll", "status"]

#: 单次 HTTP / WS 探测的预算。比 `center.register_timeout_seconds` 短：
#: `doctor` 是现场自检，不该因为 center 黑洞挂 60 秒。
PROBE_TIMEOUT_S = 5.0
#: `device.json` 的唯一合法权限（`12` §4.5.1）。
DEVICE_FILE_MODE = 0o600


def enroll(
    config: EdgeConfig,
    *,
    token: str | None,
    center: str | None,
    as_json: bool,
    quiet: bool = False,
    replace: bool = False,
) -> int:
    """申领身份并写 `device.json`。

    已有身份时，仅在显式指定替换和令牌后发登记请求。
    """
    fail = partial(_fail, as_json, quiet=quiet)
    state_dir = Path(config.agent.state_dir)
    if replace and not (token and token.strip()):
        return fail("--replace 需要显式指定 --token", code="E_EDGE_TOKEN", next_action=None)
    if replace and not state_dir.is_dir():
        return fail(
            "--replace 需要原设备的状态目录，请核对 --state-dir", code=None, next_action=None
        )
    try:
        migrated = migrate_device_file(state_dir)
    except StateError as exc:
        return fail(str(exc), code=None, next_action="retry_later")
    if migrated and not quiet and sys.stderr is not None:
        print("[edge] 旧设备身份文件已加密", file=sys.stderr)
    if not replace:
        existing = _report_existing_identity(state_dir, as_json=as_json, quiet=quiet)
        if existing is not None:
            return existing
    try:
        with lock_enrollment(state_dir):
            return _enroll_locked(
                config,
                state_dir,
                token=token,
                center=center,
                as_json=as_json,
                quiet=quiet,
                replace=replace,
            )
    except (OSError, StateError) as exc:
        return fail(f"无法完成登记操作：{exc}", code=None, next_action=None)


def auto_enroll(config: EdgeConfig, state_dir: Path) -> bool:
    """仅由成功创建状态目录的进程发起首次登记。"""
    token = config.tokens.edge_token.get_secret_value() if config.tokens else ""
    if not token or token == EDGE_TOKEN_PLACEHOLDER:
        raise StateError("内嵌配置缺少有效的注册令牌")
    try:
        with lock_initialization(state_dir):
            try:
                state_dir.mkdir(mode=STATE_DIR_MODE)
            except FileExistsError:
                return False
            with lock_enrollment(state_dir):
                result = _enroll_locked(
                    config,
                    state_dir,
                    token=token,
                    center=None,
                    as_json=False,
                    quiet=True,
                    replace=False,
                )
    except EnrollmentInProgress:
        raise EnrollmentInProgress("另一个实例正在自动登记，请等待其完成后再启动。") from None
    except OSError:
        raise StateError("无法创建状态目录或初始化锁，请检查路径和权限") from None
    except StateError:
        raise StateError("自动登记失败，请检查状态目录和内嵌 TLS 配置") from None
    if result != 0:
        raise StateError("自动登记失败，请检查中心连通性和内嵌注册令牌")
    return True


def _report_existing_identity(state_dir: Path, *, as_json: bool, quiet: bool) -> int | None:
    fail = partial(_fail, as_json, quiet=quiet)
    if os.path.lexists(state_dir / PENDING_DEVICE_FILENAME):
        return fail(
            "存在待提交的设备身份，请使用原登记命令加 --replace 恢复",
            code=None,
            next_action=None,
        )
    if os.path.lexists(state_dir / DEVICE_FILENAME):
        try:
            existing = read_device(state_dir)
        except DeviceKeyMismatch as exc:
            return fail(str(exc), code=None, next_action=None)
        except DeviceFileDamaged as exc:
            return fail(
                str(exc) + "请先重命名为 .bak 备份，再重新 enroll", code=None, next_action=None
            )
        except StateError:
            return fail(
                "无法读取现有 device.json：请先重命名为 .bak 备份，再重新 enroll",
                code=None,
                next_action=None,
            )
        if quiet:
            return 0
        _print(
            as_json,
            {
                "status": "ok",
                "registered": True,
                "already_registered": True,
                "device_code": existing.device_code,
                "center_url": (
                    None if existing.center_url is None else mask_center_url(existing.center_url)
                ),
                "device_file": str(state_dir / DEVICE_FILENAME),
                "next_action": None,
            },
            lines=[
                f"设备码：{existing.device_code}",
                _existing_password_line(existing),
                f"device.json: {state_dir / DEVICE_FILENAME}（已存在，本次未发请求）",
            ],
        )
        return 0

    return None


def _enroll_locked(
    config: EdgeConfig,
    state_dir: Path,
    *,
    token: str | None,
    center: str | None,
    as_json: bool,
    quiet: bool,
    replace: bool,
) -> int:
    fail = partial(_fail, as_json, quiet=quiet)
    if not replace:
        existing = _report_existing_identity(state_dir, as_json=as_json, quiet=quiet)
        if existing is not None:
            return existing
    elif os.path.lexists(state_dir / PENDING_DEVICE_FILENAME):
        return _commit_replacement(state_dir, as_json=as_json, quiet=quiet)
    replacing = replace and os.path.lexists(state_dir / DEVICE_FILENAME)
    if replace and not replacing:
        return fail(
            "--replace 需要原设备的状态目录，请核对 --state-dir", code=None, next_action=None
        )
    raw_token = token or ""
    if not raw_token and config.tokens is not None:
        raw_token = config.tokens.edge_token.get_secret_value()
    if not raw_token:
        # `12:335`：二进制里读不到内置 token → exit 2 + E_EDGE_TOKEN，
        # 且**不得向用户要 token**（用户手里没有）。
        return fail(
            "缺少注册令牌：请在 edge.yaml 的 tokens.edge_token 配置，或用 --token 显式指定",
            code="E_EDGE_TOKEN",
            next_action="abort_contact_vendor",
        )

    try:
        if replacing:
            if not (state_dir / INSTALL_ID_FILENAME).is_file():
                raise StateError("缺少原设备的 install_id，请核对 --state-dir")
            runtime = state_dir / RUNTIME_FILENAME
            if os.path.lexists(runtime) and not stat.S_ISREG(runtime.lstat().st_mode):
                raise StateError("runtime.json 必须为普通文件，请修正路径后重试")
            backup_device(state_dir)
        install_id = load_or_create_install_id(state_dir)
    except (OSError, StateError) as exc:
        return fail(f"无法准备 state_dir：{exc}", code=None, next_action="rerun_as_root")

    enroll_url, base = _endpoints(config, center)
    request = {
        "edge_token": raw_token,
        "install_id": install_id,
        "client_version": __version__,
        "rotate_identity": replace,
    }
    try:
        with httpx.Client(
            verify=https_verify_for(config.center.tls_verify, config.center.ca_pem),
            timeout=PROBE_TIMEOUT_S,
        ) as client:
            response = client.post(enroll_url, json=request)
    except httpx.HTTPError as exc:
        detail = str(exc).replace(raw_token, "***")
        return fail(
            mask_center_url_in_text(f"无法连接 center：{detail}", enroll_url),
            code="E_EDGE_NET",
            next_action="open_outbound",
        )

    body = _json_object_or_none(response.text)
    if response.status_code not in (200, 201) or body is None:
        code, message = _error_from_body(body, fallback="center 拒绝了登记请求")
        return fail(
            mask_center_url_in_text(message.replace(raw_token, "***"), enroll_url),
            code=code.replace(raw_token, "***") if code else None,
            next_action=_next_action_for(code),
        )

    try:
        device_id = _text_field(body, "device_id")
        device_code = _text_field(body, "device_code")
        raw_secret = _text_field(body, "device_secret")
    except ValueError as exc:
        return fail(f"center 响应缺少字段：{exc}", code=None, next_action="retry_later")

    enrolled_at = _optional_text(body, "center_time") or utc_now_rfc3339()
    if any(raw_token in field for field in (device_id, device_code, raw_secret, enrolled_at)):
        return fail("center 响应包含登记凭据", code=None, next_action="retry_later")
    local_password = generate_local_password()
    try:
        device_file = write_device(
            state_dir,
            device_id=device_id,
            device_code=device_code,
            device_secret=Secret(raw_secret),
            local_password=local_password,
            center_url=base,
            enrolled_at=enrolled_at,
            filename=PENDING_DEVICE_FILENAME if replacing else DEVICE_FILENAME,
        )
    except OSError as exc:
        return fail(
            f"中心已完成登记，但写入新身份失败：{exc}。修复状态目录后用同一命令重试",
            code=None,
            next_action="retry_later",
        )

    if replacing:
        return _commit_replacement(state_dir, as_json=as_json, quiet=quiet)
    return _print_enrolled(device_file, device_code, local_password, base, as_json, quiet)


def _commit_replacement(state_dir: Path, *, as_json: bool, quiet: bool) -> int:
    pending_file = state_dir / PENDING_DEVICE_FILENAME
    device_file = state_dir / DEVICE_FILENAME
    try:
        if not stat.S_ISREG(pending_file.lstat().st_mode):
            raise StateError("待提交身份必须为普通文件")
        device = read_device(state_dir, filename=PENDING_DEVICE_FILENAME, migrate=True)
        (state_dir / RUNTIME_FILENAME).unlink(missing_ok=True)
        pending_file.replace(device_file)
    except (OSError, StateError) as exc:
        return _fail(
            as_json,
            f"中心已完成登记，但本地提交失败：{exc}。修复状态目录后用同一命令恢复",
            code=None,
            next_action="retry_later",
            quiet=quiet,
        )
    return _print_enrolled(
        device_file, device.device_code, device.local_password, device.center_url, as_json, quiet
    )


def _print_enrolled(
    device_file: Path,
    device_code: str,
    local_password: Secret | None,
    base: str | None,
    as_json: bool,
    quiet: bool,
) -> int:

    if quiet:
        return 0
    displayed_base = None if base is None else mask_center_url(base)
    _print(
        as_json,
        {
            "status": "ok",
            "registered": True,
            "already_registered": False,
            "device_code": device_code,
            "center_url": displayed_base,
            "device_file": str(device_file),
            "next_action": None,
        },
        lines=[
            f"设备码：{device_code}",
            f"本地密码：{local_password.reveal() if local_password else '（未设置）'}",
            f"center: {displayed_base}",
            f"device.json: {device_file}（0600）",
        ],
    )
    return 0


def _check_ssh(cache_root: Path) -> dict[str, object]:
    """`doctor` 的 SSH 通道检查（只读；R28 起 Windows 不再按需下载 OpenSSH）。

    Windows 先报包内 PuTTY：`plink` 可用即通过，并顺带报 `pscp`/`puttygen` 是否在包里；
    `plink` 缺失或探测失败时回退系统 OpenSSH（PATH 上的 `ssh.exe`），并留下
    `engine_fallback`，让人一眼看出走的是回退通道。Linux 报系统 OpenSSH 与 sshpass。
    """
    started = time.monotonic()
    check: dict[str, object] = {
        "id": "ssh_client",
        "ok": False,
        # 三个字段恒定存在（缺失时为 None），JSON 消费方不必区分"没有这个键"和"没找到"。
        "engine": "openssh",
        "source": None,
        "path": None,
        "version": None,
        "fix_command": ssh_resolve.fix_command(),
    }
    if putty_resolve.engine_choice() == "plink":
        tool, plink_failure = putty_resolve.plink_state()
        check.update(
            engine="plink" if tool is not None else "openssh",
            source=tool.source if tool is not None else None,
            path=str(tool.path) if tool is not None else None,
            version=tool.version if tool is not None else None,
            putty={
                "plink": tool is not None,
                "pscp": putty_resolve.pscp() is not None,
                "puttygen": putty_resolve.puttygen() is not None,
            },
        )
        if tool is not None:
            check["ok"] = True
            check["duration_ms"] = int((time.monotonic() - started) * 1000)
            return check
        check["engine_fallback"] = plink_failure

    options = ssh_resolve.candidates()
    selected = next(ssh_resolve.usable(options), None)
    check["candidates"] = [str(candidate.path) for candidate in options]
    if selected is not None:
        candidate, _version = selected
        check.update(
            ok=True,
            engine=check["engine"],
            source=candidate.source,
            path=str(candidate.path),
            version=candidate.version,
        )
    else:
        # 回退通道也没有任何候选时，reason 要能区分"找到了但跑不起来"和"根本没有"。
        check["reason"] = "unusable" if options else "missing"
    if not ssh_resolve.IS_WINDOWS:
        # POSIX 侧只有一条口令通道：sshpass。两种失败要分开报——没装和装了但容器
        # 没有 /dev/ptmx，修法完全不同（装包 vs 挂 devpts）。
        found = ssh_resolve.sshpass_found()
        pty_ok = ssh_resolve.sshpass_usable()
        check["password_channel"] = "sshpass" if found is not None and pty_ok else None
        check["sshpass"] = str(found) if found is not None else None
        check["sshpass_pty"] = pty_ok
    check["duration_ms"] = int((time.monotonic() - started) * 1000)
    return check


def _ssh_check_lines(check: dict[str, object]) -> list[str]:
    head = (
        f"    engine={check.get('engine') or 'openssh'}"
        f" source={check.get('source') or 'none'} path={check.get('path') or '—'}"
        f" version={check.get('version') or '—'}"
    )
    lines = [head]
    putty = check.get("putty")
    if isinstance(putty, dict):
        tools = " ".join(
            f"{name}={'ok' if present else 'missing'}" for name, present in putty.items()
        )
        lines.append(f"    {tools}")
    if check.get("engine_fallback"):
        lines.append(f"    engine_fallback={check['engine_fallback']}")
    if not ssh_resolve.IS_WINDOWS:
        channel = check.get("password_channel") or "—"
        sshpass = check.get("sshpass") or "null"
        pty = "ok" if check.get("sshpass_pty") else "missing"
        lines.append(f"    password_channel={channel} sshpass={sshpass} pty={pty}")
    if not check["ok"]:
        lines.append(f"    {check['fix_command']}")
    return lines


def _ssh_diag_check(cache_root: Path) -> dict[str, object]:
    """`doctor --ssh-diag`：判断口令通道**是否具备工作条件**。

    刻意**不做真实网络连接**——那需要口令，而口令不能进 argv。动态证据靠
    `COGLINK_SSH_DEBUG=1` 在真实 `ssh_exec` 调用里采集（落到 `diag/`）。
    本子命令只把「不改代码、不连网就能查到的」那部分一次问清。
    """
    del cache_root  # 诊断只依赖包内布局与环境变量，state 目录不再参与
    findings: list[str] = []
    result: dict[str, object] = {
        "id": "ssh_password_diag",
        "ok": False,
        "runtime": ssh_diag.runtime_snapshot(),
        "environment": ssh_diag.environment_snapshot(),
        "findings": findings,
    }
    if not ssh_resolve.IS_WINDOWS:
        # POSIX 侧只有一条口令通道：sshpass。
        result.update(ok=True, reason="not_applicable")
        findings.append("密码通道诊断只针对 Windows：POSIX 侧通过 sshpass -e 提供口令。")
        return result

    tool, plink_failure = putty_resolve.plink_state()
    if tool is None:
        result["reason"] = plink_failure
        findings.append(
            "包内没有可用的 plink。Windows 会回退系统 OpenSSH，但回退通道不接受口令"
            "（askpass 已删除）——需要口令时请先修好 putty\\plink.exe。"
        )
        return result

    non_ascii = ssh_diag.has_non_ascii(tool.path)
    result["plink"] = {
        "path": str(tool.path),
        "version": tool.version,
        "source": tool.source,
        "non_ascii": non_ascii,
    }
    if non_ascii:
        findings.append(
            "plink 路径含非 ASCII 字符。口令走 `-pwfile`，文件由 plink 自己打开；"
            "若失败优先确认临时目录与包路径都不含中文。"
        )
    if ssh_diag.has_non_ascii(sys.executable):
        findings.append("edge 自身安装路径含非 ASCII 字符，同上。")
    result["ok"] = bool(tool.version) and not non_ascii
    return result


def _ssh_diag_lines(check: dict[str, object]) -> list[str]:
    head = f"  ssh 密码通道诊断：{'ok' if check['ok'] else 'FAIL'}"
    reason = check.get("reason")
    lines = [head + (f"（{reason}）" if reason else "")]
    findings = check.get("findings")
    if isinstance(findings, list):
        for finding in findings:
            lines.append(f"    - {finding}")
    plink = check.get("plink")
    if isinstance(plink, dict):
        lines.append(
            f"    plink={plink.get('path')} version={plink.get('version') or '—'}"
            f" non_ascii={plink.get('non_ascii')}"
        )
    return lines


def doctor(
    config: EdgeConfig, *, as_json: bool, diag: bool = False, show_center_url: bool = False
) -> int:
    """逐项自检：device.json、连通性、注册、SSH 通道（Windows 为 plink）。"""
    state_dir = Path(config.agent.state_dir)
    device, device_check = _device_check(state_dir)
    checks: list[dict[str, object]] = [device_check]

    base = (
        device.center_url
        if device is not None and device.center_url
        else _center_base(config.center.enroll_url)
    )
    outbound = _check_outbound(base, config)
    checks.append(outbound)
    checks.append(_check_registered(config, device, outbound_ok=outbound["ok"] is True))

    ssh_check = _check_ssh(ssh_resolve.cache_root_for(config.agent.state_dir))
    checks.append(ssh_check)
    # 诊断结论**不进 `checks`**：它只回答「口令通道能不能工作」，不该影响
    # `verdict` 与 `next_action` 的注册链路判定。
    diag_check = (
        _ssh_diag_check(ssh_resolve.cache_root_for(config.agent.state_dir)) if diag else None
    )
    next_action = _doctor_next_action(checks)
    verdict = "blocked" if next_action is not None else "ok"
    payload: dict[str, object] = {
        "status": verdict,
        "version": __version__,
        "platform": {"os": platform.system().lower(), "arch": platform.machine().lower()},
        "checks": checks,
        "next_action": next_action,
    }
    if diag_check is not None:
        payload["ssh_diag"] = diag_check
    displayed_base = base if show_center_url else mask_center_url(base)
    if not show_center_url:
        payload.update(center_url=displayed_base, center_url_masked=True)
    elif as_json:
        # The previous doctor JSON schema has no URL field. Keep stdout machine-readable.
        print(f"中心地址：{displayed_base}", file=sys.stderr)
    _print(
        as_json,
        payload,
        lines=[
            f"自检：{verdict}",
            f"中心地址：{displayed_base}",
            *(
                f"  {item['id']}: {'ok' if item['ok'] else 'FAIL'}"
                + (f"（{item['reason']}）" if item.get("reason") else "")
                for item in checks
            ),
            *_ssh_check_lines(ssh_check),
            *(_ssh_diag_lines(diag_check) if diag_check is not None else []),
            *([f"next_action: {next_action}"] if next_action else []),
        ],
    )
    return 0


def _config_sha256() -> str:
    """内嵌配置的 SHA-256 前 12 位，缺失时返回空串。"""
    from coglink.edge.__main__ import config_sha256

    return config_sha256()[:12]


def _status_center_url(url: str, show_center_url: bool) -> dict[str, object]:
    if show_center_url:
        return {"center_url": url}
    return {"center_url": mask_center_url(url), "center_url_masked": True}


def status(config: EdgeConfig, *, as_json: bool, show_center_url: bool = False) -> int:
    """只读状态：掩码 `device_code`、连接状态、最近一次错误。不输出 `device_secret`。"""
    state_dir = Path(config.agent.state_dir)
    device, device_check = _device_check(state_dir)
    if device is None:
        reason = mask_center_url_in_text(
            str(device_check.get("reason") or "device.json 不可用"),
            config.center.enroll_url,
            config.center.ws_url,
        )
        payload: dict[str, object] = {
            "status": "blocked",
            "version": __version__,
            "registered": False,
            "device_code": None,
            "config_sha256": _config_sha256(),
            **_status_center_url(_center_base(config.center.enroll_url), show_center_url),
            "state_dir": str(state_dir),
            "connection": "unregistered",
            "last_error": reason,
            "next_action": "run_enroll",
        }
        _print(
            as_json,
            payload,
            lines=[
                f"状态：blocked（{reason}）",
                f"状态目录：{state_dir}",
                "next_action: run_enroll",
            ],
        )
        return 0

    connection = "unknown"
    last_error: str | None = None
    try:
        runtime = read_runtime(state_dir)
    except StateError as exc:
        last_error = f"运行状态文件不可读：{exc}"
    else:
        if runtime is not None:
            connection = runtime.connection
            last_error = runtime.last_error

    center_url = device.center_url or _center_base(config.center.enroll_url)
    if last_error is not None:
        last_error = mask_center_url_in_text(
            last_error, center_url, config.center.enroll_url, config.center.ws_url
        )

    verdict = "ok" if connection == "connected" else "degraded"
    payload = {
        "status": verdict,
        "version": __version__,
        "registered": True,
        "device_code": mask_device_code(device.device_code),
        **_status_center_url(center_url, show_center_url),
        "state_dir": str(state_dir),
        "connection": connection,
        "last_error": last_error,
        "next_action": None,
    }
    _print(
        as_json,
        payload,
        lines=[
            f"状态：{verdict}",
            f"设备码：{payload['device_code']}",
            f"连接：{connection}",
            f"状态目录：{state_dir}",
            f"最近错误：{last_error or '无'}",
        ],
    )
    return 0


# ------------------------------------------------------------------ 检查项


def _device_check(state_dir: Path) -> tuple[DeviceIdentity | None, dict[str, object]]:
    path = state_dir / DEVICE_FILENAME
    mode = file_mode(path)
    if mode is None:
        return None, {
            "id": "device_file",
            "ok": False,
            "path": str(path),
            "mode": None,
            "reason": "device.json 不存在",
        }
    rendered = f"{mode:04o}"
    if mode != DEVICE_FILE_MODE:
        return None, {
            "id": "device_file",
            "ok": False,
            "path": str(path),
            "mode": rendered,
            "reason": "权限必须是 0600",
        }
    try:
        device = read_device(state_dir)
    except StateError as exc:
        return None, {
            "id": "device_file",
            "ok": False,
            "path": str(path),
            "mode": rendered,
            "reason": str(exc),
        }
    return device, {"id": "device_file", "ok": True, "path": str(path), "mode": rendered}


def _check_outbound(base: str, config: EdgeConfig) -> dict[str, object]:
    started = time.monotonic()
    try:
        with httpx.Client(
            verify=https_verify_for(config.center.tls_verify, config.center.ca_pem),
            timeout=PROBE_TIMEOUT_S,
        ) as client:
            client.get(base)
    except httpx.HTTPError as exc:
        return {
            "id": "outbound_center",
            "ok": False,
            "reason": mask_center_url_in_text(str(exc), base),
        }
    latency_ms = int((time.monotonic() - started) * 1000)
    return {"id": "outbound_center", "ok": True, "latency_ms": latency_ms}


def _check_registered(
    config: EdgeConfig, device: DeviceIdentity | None, *, outbound_ok: bool
) -> dict[str, object]:
    if device is None:
        return {"id": "registered", "ok": False, "reason": "缺少可用身份（device.json）"}
    if not outbound_ok:
        return {"id": "registered", "ok": False, "reason": "center 不可达，未尝试注册"}
    ok, code = asyncio.run(
        _probe_register(
            config.center.ws_url,
            device,
            tls_verify=config.center.tls_verify,
            ca_pem=config.center.ca_pem,
        )
    )
    payload: dict[str, object] = {
        "id": "registered",
        "ok": ok,
        "device_code": mask_device_code(device.device_code),
    }
    if not ok:
        payload["reason"] = mask_center_url_in_text(code or "注册被拒绝", config.center.ws_url)
    return payload


def _doctor_next_action(checks: list[dict[str, object]]) -> str | None:
    by_id = {item["id"]: item for item in checks}
    device = by_id["device_file"]
    outbound = by_id["outbound_center"]
    registered = by_id["registered"]
    if device["ok"] is not True:
        return "run_enroll"
    if outbound["ok"] is not True:
        return "open_outbound"
    if registered["ok"] is not True:
        return _next_action_for(str(registered.get("reason") or "")) or "run_enroll"
    return None


# ------------------------------------------------------------------ WS 探测


class _ProbeConnectKwargs(TypedDict):
    open_timeout: float
    ping_interval: None
    ssl: NotRequired[ssl.SSLContext | bool]


async def _probe_register(
    ws_url: str,
    device: DeviceIdentity,
    *,
    tls_verify: bool = True,
    ca_pem: str | None = None,
) -> tuple[bool, str | None]:
    """用 `device.json` 的凭据真发一次 `register`，然后立即断开。

    这不是 `enroll`：不换身份、不写文件；center 会刷新 `last_seen_at`，属于自检的正常副作用。
    """
    frame = {
        "type": "register",
        "request_id": new_request_id(),
        "role": "edge",
        "entity_id": device.device_id,
        "secret": device.device_secret.reveal(),
        "protocol": PROTOCOL_VERSION,
        "capabilities": [
            "tcp_probe",
            f"os={platform.system().lower()}",
            f"arch={platform.machine().lower()}",
            f"agent_version={__version__}",
        ],
        "client_version": __version__,
    }
    connect_kwargs: _ProbeConnectKwargs = {
        "open_timeout": PROBE_TIMEOUT_S,
        "ping_interval": None,
    }
    context = ssl_context_for(ws_url, tls_verify, ca_pem)
    if context is not None:
        connect_kwargs["ssl"] = context
    try:
        async with websockets.connect(ws_url, **connect_kwargs) as socket:
            await socket.send(json.dumps(frame, ensure_ascii=False))
            raw = await asyncio.wait_for(socket.recv(), timeout=PROBE_TIMEOUT_S)
    except (OSError, TimeoutError, WebSocketException) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    payload = _json_object_or_none(text)
    if payload is None:
        return False, "对端响应不是 JSON 对象"
    if payload.get("type") == "error":
        return False, _optional_text(payload, "code") or "E_AUTH_UNAUTHORIZED"
    ok = payload.get("type") == "registered" and payload.get("ok") is True
    return ok, None


# ------------------------------------------------------------------ 输出与解析


def _print(as_json: bool, payload: dict[str, object], *, lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    for line in lines:
        print(line)


def _fail(
    as_json: bool, message: str, *, code: str | None, next_action: str | None, quiet: bool = False
) -> int:
    if quiet:
        return 1
    if as_json:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "registered": False,
                    "device_code": None,
                    "error": {"code": code, "message": message},
                    "next_action": next_action,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    else:
        print(f"登记失败：{message}", file=sys.stderr)
        if next_action is not None:
            print(f"next_action: {next_action}", file=sys.stderr)
    return 1


def _existing_password_line(device: DeviceIdentity) -> str:
    """已有 device.json 也把本地密码打出来；旧设备没有字段时说明兼容行为。"""
    if device.local_password is None:
        return "本地密码：（旧设备未设置；连接时接受任意密码）"
    return f"本地密码：{device.local_password.reveal()}"


def _endpoints(config: EdgeConfig, center: str | None) -> tuple[str, str]:
    """返回 `(enroll_url, center_base)`。`--center` 允许给基址或完整 enroll 地址。"""
    base = (center or _center_base(config.center.enroll_url)).rstrip("/")
    if base.endswith(ENROLL_PATH):
        return base, base[: -len(ENROLL_PATH)]
    return f"{base}{ENROLL_PATH}", base


def _center_base(enroll_url: str) -> str:
    return enroll_url[: -len(ENROLL_PATH)] if enroll_url.endswith(ENROLL_PATH) else enroll_url


def _json_object_or_none(text: str) -> dict[str, object] | None:
    try:
        parsed: object = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): value for key, value in parsed.items()}


def _text_field(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(key)
    return value


def _optional_text(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _error_from_body(body: dict[str, object] | None, *, fallback: str) -> tuple[str | None, str]:
    if body is None:
        return None, fallback
    error = body.get("error")
    if not isinstance(error, dict):
        return None, _optional_text(body, "message") or fallback
    code = _optional_text(error, "code")
    message = _optional_text(error, "message") or fallback
    return code, message


def _next_action_for(code: str | None) -> str | None:
    match code:
        case "E_EDGE_TOKEN":
            return "abort_contact_vendor"
        case "E_EDGE_ENROLL_RATE":
            return "retry_later"
        case "E_EDGE_NET":
            return "open_outbound"
        case "E_DEVICE_RESET" | "E_DEVICE_EVICTED":
            return "run_enroll"
        case _:
            return None
