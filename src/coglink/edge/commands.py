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
import contextlib
import json
import os
import platform
import ssl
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
from coglink.common.config import EdgeConfig
from coglink.common.credentials import Secret
from coglink.common.ids import new_request_id
from coglink.common.time import utc_now_rfc3339
from coglink.edge import ssh_diag, ssh_fetch, ssh_resolve
from coglink.edge.state import (
    DEVICE_FILENAME,
    DeviceIdentity,
    StateError,
    file_mode,
    generate_local_password,
    load_or_create_install_id,
    mask_device_code,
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
    config: EdgeConfig, *, token: str | None, center: str | None, as_json: bool, quiet: bool = False
) -> int:
    """申领身份并写 `device.json`。

    已有 `device.json` 时不发请求（`12` §4.2「已有 device.json 时不发请求」）。
    自动登记使用 `quiet`，由启动入口统一显示运行信息。
    """
    fail = partial(_fail, as_json, quiet=quiet)
    state_dir = Path(config.agent.state_dir)
    if os.path.lexists(state_dir / DEVICE_FILENAME):
        try:
            existing = read_device(state_dir)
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
                "center_url": existing.center_url,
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
        install_id = load_or_create_install_id(state_dir)
    except (OSError, StateError) as exc:
        return fail(f"无法准备 state_dir：{exc}", code=None, next_action="rerun_as_root")

    enroll_url, base = _endpoints(config, center)
    request = {
        "edge_token": raw_token,
        "install_id": install_id,
        "client_version": __version__,
        "rotate_identity": False,
    }
    try:
        with httpx.Client(
            verify=https_verify_for(config.center.tls_verify, config.center.ca_pem),
            timeout=PROBE_TIMEOUT_S,
        ) as client:
            response = client.post(enroll_url, json=request)
    except httpx.HTTPError as exc:
        return fail(
            f"无法连接 center：{exc}",
            code="E_EDGE_NET",
            next_action="open_outbound",
        )

    body = _json_object_or_none(response.text)
    if response.status_code not in (200, 201) or body is None:
        code, message = _error_from_body(body, fallback="center 拒绝了登记请求")
        return fail(message, code=code, next_action=_next_action_for(code))

    try:
        device_id = _text_field(body, "device_id")
        device_code = _text_field(body, "device_code")
        raw_secret = _text_field(body, "device_secret")
    except ValueError as exc:
        return fail(f"center 响应缺少字段：{exc}", code=None, next_action="retry_later")

    enrolled_at = _optional_text(body, "center_time") or utc_now_rfc3339()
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
        )
    except OSError as exc:
        return fail(f"写入 device.json 失败：{exc}", code=None, next_action="rerun_as_root")

    if quiet:
        return 0
    _print(
        as_json,
        {
            "status": "ok",
            "registered": True,
            "already_registered": False,
            "device_code": device_code,
            "center_url": base,
            "device_file": str(device_file),
            "next_action": None,
        },
        lines=[
            f"设备码：{device_code}",
            f"本地密码：{local_password.reveal()}",
            f"center: {base}",
            f"device.json: {device_file}（0600）",
        ],
    )
    return 0


def _check_ssh(cache_root: Path, *, fix: bool) -> dict[str, object]:
    started = time.monotonic()
    options = ssh_resolve.candidates(cache_root=cache_root)
    selected = next(ssh_resolve.usable(options), None)
    repair: ssh_fetch.FetchResult | None = None
    if fix and selected is None:
        if ssh_resolve.IS_WINDOWS:
            repair = asyncio.run(
                ssh_fetch.fetch(
                    cache_root,
                    budget=ssh_fetch.REPAIR_BUDGET,
                    helpers=[ssh_resolve.exe_dir() / "ssh" / "coglink-askpass.exe"],
                    refresh=any(candidate.source == "cache" for candidate in options),
                )
            )
            options = ssh_resolve.candidates(cache_root=cache_root)
            selected = next(ssh_resolve.usable(options), None)
        else:
            repair = ssh_fetch.FetchResult(
                False, "download_failed", detail="自动修复仅适用于 Windows"
            )

    source, path, version = "none", None, None
    askpass = False
    if selected is not None:
        candidate, _version = selected
        source = "bundled" if candidate.source == "meipass" else candidate.source
        path, version = str(candidate.path), candidate.version
        if ssh_resolve.IS_WINDOWS:
            with contextlib.suppress(OSError):
                askpass = ssh_resolve.askpass_for(ssh_resolve.exe_dir(), cache_root) is not None
    check: dict[str, object] = {
        "id": "ssh_client",
        "ok": selected is not None,
        "source": source,
        "path": path,
        "version": version,
        "askpass": askpass,
        "fix_command": ssh_resolve.fix_command(),
    }
    if selected is None:
        check["reason"] = (
            repair.reason if repair and not repair.ok else "unusable" if options else "missing"
        )
    if not ssh_resolve.IS_WINDOWS:
        # POSIX 侧只有一条口令通道：sshpass。两种失败要分开报——没装和装了但容器
        # 没有 /dev/ptmx，修法完全不同（装包 vs 挂 devpts）。
        found = ssh_resolve.sshpass_found()
        pty_ok = ssh_resolve.sshpass_usable()
        check["password_channel"] = "sshpass" if found is not None and pty_ok else None
        check["sshpass"] = str(found) if found is not None else None
        check["sshpass_pty"] = pty_ok
    if fix:
        check["repair"] = {
            "source": repair.source if repair else source,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "path": str(repair.path) if repair and repair.path is not None else path,
            "version": version,
            "detail": repair.detail if repair else None,
        }
    return check


def _ssh_check_lines(check: dict[str, object]) -> list[str]:
    repair = check.get("repair")
    source = repair.get("source") if isinstance(repair, dict) else check["source"]
    path = repair.get("path") if isinstance(repair, dict) else check["path"]
    head = (
        f"    source={source or 'none'} path={path or '—'}"
        f" version={check['version'] or '—'}"
    )
    if ssh_resolve.IS_WINDOWS:
        # Windows 的口令通道是 askpass，缺它才是真问题。
        lines = [f"{head} askpass={'ok' if check['askpass'] else 'missing'}"]
    else:
        # POSIX 走 sshpass，askpass 已不是这条链路的组件，不该再报缺失。
        channel = check.get("password_channel") or "—"
        sshpass = check.get("sshpass") or "null"
        pty = "ok" if check.get("sshpass_pty") else "missing"
        lines = [f"{head} password_channel={channel} sshpass={sshpass} pty={pty}"]
    if isinstance(repair, dict):
        lines.append(f"    duration_ms={repair['duration_ms']}")
        if repair.get("detail"):
            lines.append(f"    {repair['detail']}")
    if not check["ok"] or (ssh_resolve.IS_WINDOWS and not check["askpass"]):
        lines.append(f"    {check['fix_command']}")
    return lines


def _ssh_diag_check(cache_root: Path) -> dict[str, object]:
    """`doctor --ssh-diag`：判断口令通道**是否具备工作条件**。

    这里刻意**不做真实网络连接**——那需要口令，而口令不能进 argv。动态证据靠
    `COGLINK_SSH_DEBUG=1` 在真实 `ssh_exec` 调用里采集（`ssh -E` 落到 `diag/`）。
    本子命令负责把「不改代码、不连网就能查到的」那部分一次问清。
    """
    findings: list[str] = []
    result: dict[str, object] = {
        "id": "ssh_password_diag",
        "ok": False,
        "runtime": ssh_diag.runtime_snapshot(),
        "environment": ssh_diag.environment_snapshot(),
        "findings": findings,
    }
    if not ssh_resolve.IS_WINDOWS:
        result.update(ok=True, reason="not_applicable")
        findings.append(
            "密码通道诊断只针对 Windows：POSIX 侧通过 sshpass -e 提供口令。"
        )
        return result

    selected = next(ssh_resolve.usable(ssh_resolve.candidates(cache_root=cache_root)), None)
    if selected is None:
        result["reason"] = "ssh_missing"
        findings.append("没有可用的 ssh 客户端；先跑 doctor --fix-ssh。")
        return result

    candidate, _version = selected
    result["ssh"] = {
        "path": str(candidate.path),
        "version": candidate.version,
        "source": candidate.source,
    }

    askpass = ssh_resolve.askpass_for(ssh_resolve.exe_dir(), cache_root)
    if askpass is None:
        result["reason"] = "askpass_missing"
        findings.append("找不到 coglink-askpass.exe；密码认证必然失败。")
        return result

    # 固定探测口令，绝不使用真实口令。
    check = asyncio.run(ssh_diag.check_askpass(askpass, "coglink-diag-probe"))
    non_ascii = ssh_diag.has_non_ascii(askpass)
    result["askpass"] = {
        "path": str(askpass),
        "non_ascii": non_ascii,
        "selfcheck": check.as_details(),
    }
    if not check.ok:
        result["reason"] = check.status
        findings.append(f"askpass 自检失败（{check.status}）：{check.detail}")
    if non_ascii:
        findings.append(
            "askpass 路径含非 ASCII 字符。Win32-OpenSSH 在部分版本用 ANSI 接口创建该子进程，"
            "由 ssh 去起它必然失败，而从 Python（宽字符接口）起同一个文件是成功的——"
            "与「口令从未送达」的现象一致，优先按这一条排查。"
        )
    if ssh_diag.has_non_ascii(sys.executable):
        findings.append("edge 自身安装路径含非 ASCII 字符，同上。")
    environment = ssh_diag.environment_snapshot()
    # 只作为快照上报，不作结论：`_password_environment` 是从 `dict(os.environ)` 起手
    # 再无条件覆盖这两个变量的，外面预设的值根本到不了 ssh。写成 finding 会把人
    # 引到一个代码上不成立的方向。
    result["environment"] = environment
    result["ok"] = check.ok and not non_ascii
    return result


def _ssh_diag_lines(check: dict[str, object]) -> list[str]:
    head = f"  ssh 密码通道诊断：{'ok' if check['ok'] else 'FAIL'}"
    reason = check.get("reason")
    lines = [head + (f"（{reason}）" if reason else "")]
    findings = check.get("findings")
    if isinstance(findings, list):
        for finding in findings:
            lines.append(f"    - {finding}")
    askpass = check.get("askpass")
    if isinstance(askpass, dict):
        selfcheck = askpass.get("selfcheck")
        status = selfcheck.get("status") if isinstance(selfcheck, dict) else "—"
        lines.append(
            f"    askpass={askpass.get('path')} non_ascii={askpass.get('non_ascii')}"
            f" selfcheck={status}"
        )
    return lines


def doctor(
    config: EdgeConfig, *, as_json: bool, fix_ssh: bool = False, diag: bool = False
) -> int:
    """Report registration checks and optionally repair the Windows SSH client."""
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

    ssh_check = _check_ssh(ssh_resolve.cache_root_for(config.agent.state_dir), fix=fix_ssh)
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
    _print(
        as_json,
        payload,
        lines=[
            f"自检：{verdict}",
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
    return int(fix_ssh and ssh_check["ok"] is not True)


def _config_sha256() -> str:
    """内嵌 `edge.yaml` 的 sha256 前 12 位（`--version` 保持纯版本号，指纹放这里）。"""
    from coglink.edge.__main__ import config_sha256

    try:
        return config_sha256()[:12]
    except Exception:  # noqa: BLE001 - 指纹取不到不该让 status 失败
        return ""


def status(config: EdgeConfig, *, as_json: bool) -> int:
    """只读状态：掩码 `device_code`、连接状态、最近一次错误。不输出 `device_secret`。"""
    state_dir = Path(config.agent.state_dir)
    device, device_check = _device_check(state_dir)
    if device is None:
        reason = str(device_check.get("reason") or "device.json 不可用")
        payload: dict[str, object] = {
            "status": "blocked",
            "version": __version__,
            "registered": False,
            "device_code": None,
            "config_sha256": _config_sha256(),
            "center_url": _center_base(config.center.enroll_url),
            "connection": "unregistered",
            "last_error": reason,
            "next_action": "run_enroll",
        }
        _print(
            as_json,
            payload,
            lines=[
                f"状态：blocked（{reason}）",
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

    verdict = "ok" if connection == "connected" else "degraded"
    payload = {
        "status": verdict,
        "version": __version__,
        "registered": True,
        "device_code": mask_device_code(device.device_code),
        "center_url": device.center_url or _center_base(config.center.enroll_url),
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
        return {"id": "outbound_center", "ok": False, "reason": str(exc)}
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
        payload["reason"] = code or "注册被拒绝"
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
