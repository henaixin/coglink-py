"""Run the ssh_exec action through a resolved local OpenSSH client."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol

from coglink.common.log import get_logger
from coglink.edge import ssh_fetch, ssh_resolve
from coglink.edge.process import (
    IS_WINDOWS,
    StreamCapture,
    capture,
    decode,
    kill_process_group,
    spawn,
)
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

logger = get_logger(__name__)

#: 动作名，与 `LANE_BY_ACTION` / center 的 `SUPPORTED_ACTIONS` 一致。
SSH_EXEC: Final = "ssh_exec"

#: `timeout_ms` 缺省值与上限。
DEFAULT_TIMEOUT_MS: Final = 30_000
MAX_TIMEOUT_MS: Final = 600_000

#: 每个输出流最多回传的字节数（stdout 与 stderr 各自计算）。
OUTPUT_LIMIT_BYTES: Final = 64 * 1024

#: 默认 SSH 端口。
DEFAULT_PORT: Final = 22

#: 端口合法区间。
MIN_PORT: Final = 1
MAX_PORT: Final = 65_535

#: 传给 askpass 脚本的环境变量名。密码只在环境里，不在 argv 里。
PASSWORD_ENV: Final = "COGLINK_SSH_PASSWORD"


# --------------------------------------------------------------------- 参数


class ParamError(ValueError):
    """参数不合法。携带一句人读说明，直接进 `E_INVALID_PARAMS` 的 message。"""


@dataclass(frozen=True, slots=True)
class SshParams:
    """校验后的 ssh 执行参数。`password` 与 `private_key_path` 至多一个。"""

    host: str
    port: int
    username: str
    command: str
    timeout_ms: int
    password: str | None
    private_key_path: str | None
    known_hosts: str | None


def _require_text(params: dict[str, object], key: str, label: str) -> str:
    raw = params.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError(f"{label} 必须是非空字符串")
    if "\x00" in raw:
        raise ParamError(f"{label} 不能包含 NUL 字符")
    return raw.strip() if key != "command" else raw


def _parse_host(params: dict[str, object]) -> str:
    host = _require_text(params, "host", "host")
    if any(char.isspace() for char in host):
        raise ParamError("host 不能包含空白字符")
    if host.startswith("-"):
        raise ParamError("host 不能以 - 开头")
    if "://" in host or "/" in host or "@" in host:
        raise ParamError("host 只能是主机名或 IP，不带协议、路径与用户名")
    return host


def _parse_username(params: dict[str, object]) -> str:
    username = _require_text(params, "username", "username")
    if any(char.isspace() for char in username):
        raise ParamError("username 不能包含空白字符")
    if username.startswith("-") or "@" in username:
        raise ParamError("username 不能以 - 开头，也不能包含 @")
    return username


def _parse_command(params: dict[str, object]) -> str:
    return _require_text(params, "command", "command")


def _parse_port(params: dict[str, object]) -> int:
    raw = params.get("port", DEFAULT_PORT)
    # bool 是 int 的子类，`True` 会被当成端口 1——显式排掉。
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("port 必须是整数")
    if not MIN_PORT <= raw <= MAX_PORT:
        raise ParamError(f"port 必须在 {MIN_PORT}~{MAX_PORT} 之间，实际 {raw}")
    return raw


def _parse_timeout_ms(params: dict[str, object]) -> int:
    raw = params.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("timeout_ms 必须是整数毫秒")
    if raw <= 0:
        raise ParamError(f"timeout_ms 必须为正，实际 {raw}")
    # 契约：越界按上限截断，不报错。
    return min(raw, MAX_TIMEOUT_MS)


def _optional_path(params: dict[str, object], key: str, label: str) -> str | None:
    raw = params.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError(f"{label} 必须是非空字符串")
    if "\x00" in raw:
        raise ParamError(f"{label} 不能包含 NUL 字符")
    return raw


def _validate_password(value: object, label: str) -> str:
    if not isinstance(value, str) or value == "":
        raise ParamError(f"{label} 必须是非空字符串")
    if "\x00" in value:
        raise ParamError(f"{label} 不能包含 NUL 字符")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ParamError(f"{label} 必须是有效的 UTF-8 文本") from exc
    if size > 1024:
        raise ParamError(f"{label} 长度不能超过 1024 B")
    return value


def _parse_auth(params: dict[str, object]) -> tuple[str | None, str | None]:
    """解析鉴权：`auth.password` / `auth.private_key_path`，或顶层 `password`。

    顶层 `password` 与 `auth.password` **等价**（题面写法就是顶层）。两者同时出现
    视为参数冲突——静默选一个会让调用方以为另一份生效，R7 的 `Permission denied`
    正是这么来的。
    """
    raw = params.get("auth")
    top_level_password = params.get("password")
    if top_level_password is not None:
        if raw is not None:
            raise ParamError("password 与 auth 不能同时提供")
        return _validate_password(top_level_password, "password"), None
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        raise ParamError("auth 必须是对象")
    password = raw.get("password")
    private_key_path = raw.get("private_key_path")
    if password is not None:
        password = _validate_password(password, "auth.password")
    if private_key_path is not None:
        if not isinstance(private_key_path, str) or not private_key_path.strip():
            raise ParamError("auth.private_key_path 必须是非空字符串")
        if "\x00" in private_key_path:
            raise ParamError("auth.private_key_path 不能包含 NUL 字符")
    if (password is None) == (private_key_path is None):
        raise ParamError("auth 必须且只能提供 password 或 private_key_path 之一")
    return password, private_key_path


def parse_params(params: dict[str, object]) -> SshParams:
    """解析并校验参数。任何不合规都抛 `ParamError`。"""
    password, private_key_path = _parse_auth(params)
    return SshParams(
        host=_parse_host(params),
        port=_parse_port(params),
        username=_parse_username(params),
        command=_parse_command(params),
        timeout_ms=_parse_timeout_ms(params),
        password=password,
        private_key_path=private_key_path,
        known_hosts=_optional_path(params, "known_hosts", "known_hosts"),
    )


# --------------------------------------------------------------------- 错误对象


def invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"ssh_exec 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint=(
            '形如 {"host": "10.0.0.20", "username": "admin", '
            '"command": "uname -a", "auth": {"password": "***"}}'
        ),
    )


def task_failed_error(
    request_id: str, message: str, *, details: dict[str, object], hint: str | None = None
) -> ErrorObject:
    """明确执行失败（含超时被终止）。`E_TASK_FAILED` 不可自动重试。"""
    return ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message=message,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        details=details,
        hint=hint,
    )


# --------------------------------------------------------------------- 平台分支


def _connect_timeout_s(timeout_ms: int) -> int:
    """ssh 的 `ConnectTimeout` 以秒为单位，向上取整且至少 1 秒。"""
    return max(1, (timeout_ms + 999) // 1000)


def build_argv(
    params: SshParams,
    *,
    ssh: str = "ssh",
    legacy: bool = False,
    legacy_options: tuple[str, ...] = (),
) -> list[str]:
    """把参数转成 `ssh` 的 argv。**密码永远不进这里。**"""
    argv = [
        ssh,
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=" + str(_connect_timeout_s(params.timeout_ms)),
        "-o",
        "ConnectionAttempts=1",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-o",
        "RequestTTY=no",
        "-o",
        "LogLevel=ERROR",
    ]
    if params.known_hosts is not None:
        argv += ["-o", f"UserKnownHostsFile={params.known_hosts}"]
    if params.password is not None:
        # 密码认证：关掉键盘交互式以外的自动尝试，避免用错本机密钥后静默失败。
        argv += [
            "-o",
            "BatchMode=no",
            "-o",
            "PreferredAuthentications=password,keyboard-interactive",
            "-o",
            "PubkeyAuthentication=no",
        ]
    else:
        argv += ["-o", "BatchMode=yes"]
    if params.private_key_path is not None:
        argv += ["-i", params.private_key_path, "-o", "IdentitiesOnly=yes"]
    if legacy:
        for option in legacy_options:
            argv += ["-o", option]
    argv += ["-p", str(params.port), f"{params.username}@{params.host}", params.command]
    return argv


@contextlib.contextmanager
def _askpass_environment(
    password: str | None, *, askpass: Path | None = None
) -> Iterator[dict[str, str]]:
    """Pass the password in the child environment and remove any POSIX helper on exit."""
    env = dict(os.environ)
    if password is None:
        yield env
        return

    env.update(
        SSH_ASKPASS_REQUIRE="force",
        DISPLAY=env.get("DISPLAY") or ":0",
        COGLINK_SSH_PASSWORD=password,
    )
    if askpass is not None:
        env["SSH_ASKPASS"] = str(askpass)
        yield env
        return

    fd, path = tempfile.mkstemp(prefix="coglink-askpass-", suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(f"#!/bin/sh\nprintf '%s\\n' \"${PASSWORD_ENV}\"\n")
        os.chmod(path, 0o700)
        env["SSH_ASKPASS"] = path
        yield env
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


FailureKind = Literal["handshake_failed", "auth_failed", "remote_failed", "timeout"]
_HANDSHAKE_FAILURE = re.compile(
    rb"\b(?:no matching (?:host key|key exchange|key type|cipher|mac)\b|"
    rb"no common algorithms?\b)",
    re.IGNORECASE,
)
_AUTH_FAILURE = re.compile(rb"(?:permission denied \(.*\)|too many authentication failures)", re.I)


class Engine(Protocol):
    name: str

    def build_argv(
        self, params: SshParams, *, ssh: str, legacy: bool, legacy_options: tuple[str, ...]
    ) -> list[str]: ...

    def classify(self, outcome: SshOutcome) -> FailureKind | None: ...


class OpenSSHEngine:
    name = "openssh"
    build_argv = staticmethod(build_argv)

    def classify(self, outcome: SshOutcome) -> FailureKind | None:
        if outcome.timed_out:
            return "timeout"
        if outcome.exit_code == 0:
            return None
        if outcome.exit_code == 255 and not outcome.stdout.data:
            if _HANDSHAKE_FAILURE.search(outcome.stderr.data):
                return "handshake_failed"
            if _AUTH_FAILURE.search(outcome.stderr.data):
                return "auth_failed"
        return "remote_failed"


# --------------------------------------------------------------------- 执行


@dataclass(frozen=True, slots=True)
class SshOutcome:
    """执行结果的纯数据视图，便于单测直接断言。"""

    exit_code: int
    stdout: StreamCapture
    stderr: StreamCapture
    duration_ms: int
    timed_out: bool


async def _execute(
    params: SshParams,
    ssh: Path,
    engine: Engine,
    legacy_options: tuple[str, ...],
    *,
    askpass: Path | None,
    timeout: float,
) -> SshOutcome:
    """起 ssh → 读两个流 → 到点杀进程组 → 返回结果。"""
    argv = engine.build_argv(
        params, ssh=str(ssh), legacy=bool(legacy_options), legacy_options=legacy_options
    )
    started = time.monotonic()

    with _askpass_environment(params.password, askpass=askpass) as env:
        process = await spawn(argv, env=env)
        stdout_task = asyncio.create_task(
            capture(process.stdout, OUTPUT_LIMIT_BYTES), name="coglink-ssh-stdout"
        )
        stderr_task = asyncio.create_task(
            capture(process.stderr, OUTPUT_LIMIT_BYTES), name="coglink-ssh-stderr"
        )

        timed_out = False
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout)
        except TimeoutError:
            timed_out = True
            await kill_process_group(process)
            await process.wait()
        except asyncio.CancelledError:
            await kill_process_group(process)
            with contextlib.suppress(ProcessLookupError):
                await process.wait()
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            raise

        stdout = await stdout_task
        stderr = await stderr_task

    return SshOutcome(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
        duration_ms=max(int((time.monotonic() - started) * 1000), 0),
        timed_out=timed_out,
    )


# --------------------------------------------------------------------- handler


def _result_data(outcome: SshOutcome) -> dict[str, object]:
    return {
        "exit_code": outcome.exit_code,
        "stdout": decode(outcome.stdout.data),
        "stderr": decode(outcome.stderr.data),
        "stdout_truncated": outcome.stdout.truncated,
        "stderr_truncated": outcome.stderr.truncated,
        "duration_ms": outcome.duration_ms,
        "timed_out": outcome.timed_out,
    }


def _auth_kind(params: SshParams) -> str:
    if params.password is not None:
        return "password"
    if params.private_key_path is not None:
        return "key"
    return "agent"


def _log_params(params: SshParams) -> None:
    """只记长度与哈希；命令明文绝不进日志（`05` §二 末条）。"""
    logger.info(
        "ssh_exec 开始",
        host=params.host,
        port=params.port,
        username=params.username,
        command_length=len(params.command),
        command_sha256=hashlib.sha256(params.command.encode("utf-8")).hexdigest(),
        timeout_ms=params.timeout_ms,
        auth=_auth_kind(params),
        known_hosts=params.known_hosts is not None,
    )


async def ssh_exec_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`ssh_exec` 的 handler。参数错、起不来、超时都折成结果帧，不向 runner 抛异常。"""
    try:
        params = parse_params(task.params)
    except ParamError as exc:
        logger.info("ssh_exec 参数非法", task_id=task.task_id, detail=str(exc))
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=invalid_params_error(task.request_id, str(exc)),
        )

    _log_params(params)
    await sink.report("connecting", f"{params.username}@{params.host}:{params.port}")

    raw_cache_root = task.params.get("_ssh_cache_root")
    cache_root = Path(raw_cache_root) if isinstance(raw_cache_root, str) else None
    options = ssh_resolve.candidates(cache_root=cache_root)
    engine: Engine = OpenSSHEngine()
    attempts: list[dict[str, object]] = []
    details: dict[str, object] = {
        "engine": engine.name,
        "source": None,
        "version": None,
        "path": None,
        "candidates": [str(candidate.path) for candidate in options],
        "cache_dir": str(cache_root / ssh_fetch.CACHE_NAME) if cache_root is not None else None,
        "fix_command": ssh_resolve.fix_command(),
        "legacy_fallback": False,
        "attempts": attempts,
    }
    # Probe off the WS loop: a missing or unresponsive client must not stall heartbeats.
    usable = ssh_resolve.usable(options)
    selected = await asyncio.to_thread(next, usable, None)
    if selected is None:
        reason = "unusable" if options else "missing"
        return _resolution_failure(task, details, reason, "未找到可用的 OpenSSH 客户端")

    askpass = None
    if params.password is not None and IS_WINDOWS:
        with contextlib.suppress(OSError):
            askpass = ssh_resolve.askpass_for(ssh_resolve.exe_dir(), cache_root)
        if askpass is None:
            _record_candidate(details, selected[0])
            return _resolution_failure(task, details, "missing", "未找到 coglink-askpass.exe")

    compatible = (
        (candidate, version)
        for candidate, version in usable
        if params.password is None or ssh_resolve.askpass_supported(version, sys.platform)
    )
    if params.password is not None and not ssh_resolve.askpass_supported(selected[1], sys.platform):
        _record_candidate(details, selected[0])
        selected = await asyncio.to_thread(next, compatible, None)
        if selected is None:
            return _resolution_failure(
                task, details, "unusable", "密码认证需要 OpenSSH 8.4 或更新版本"
            )

    deadline = time.monotonic() + params.timeout_ms / 1000
    legacy_enabled = os.environ.get("COGLINK_SSH_LEGACY") != "off"
    legacy_options: tuple[str, ...] = ()
    switched = False
    while True:
        candidate, version = selected
        _record_candidate(details, candidate)
        logger.info(
            "ssh_exec 使用 OpenSSH",
            path=str(candidate.path),
            source=candidate.source,
            version=candidate.version,
        )
        attempt: dict[str, object] = {
            "path": str(candidate.path),
            "source": candidate.source,
            "version": candidate.version,
            "legacy": bool(legacy_options),
        }
        attempts.append(attempt)
        try:
            outcome = await _execute(
                params,
                candidate.path,
                engine,
                legacy_options,
                askpass=askpass,
                timeout=max(0, deadline - time.monotonic()),
            )
        except OSError as exc:
            reason = "missing" if isinstance(exc, FileNotFoundError) else "not_executable"
            attempt["reason"] = reason
            logger.warning(
                "ssh_exec 无法启动", path=str(candidate.path), error_type=type(exc).__name__
            )
            return _resolution_failure(task, details, reason, "ssh 无法启动")

        failure = engine.classify(outcome)
        attempt["exit_code"] = outcome.exit_code
        if failure is not None:
            attempt["failure_kind"] = failure
        if failure != "handshake_failed" or not legacy_enabled or switched:
            break
        if (
            len(attempts) == 1
            and time.monotonic() < deadline
            and (legacy_options := ssh_resolve.legacy_profile(version))
        ):
            details["legacy_fallback"] = True
            logger.info("ssh_exec 放宽握手算法", path=str(candidate.path), options=legacy_options)
            continue
        if time.monotonic() >= deadline:
            break
        fallback = await asyncio.to_thread(next, compatible, None)
        if fallback is None or time.monotonic() >= deadline:
            break
        selected = fallback
        switched = True
        legacy_options = ()

    return _execution_result(task, params, outcome, failure, details)


def _record_candidate(details: dict[str, object], candidate: ssh_resolve.Candidate) -> None:
    details.update(source=candidate.source, path=str(candidate.path), version=candidate.version)


def _resolution_failure(
    task: TaskMessage, details: dict[str, object], reason: str, message: str
) -> ResultMessage:
    paths = details["candidates"]
    hint = f"候选路径：{paths}。请运行 {details['fix_command']}。"
    if IS_WINDOWS:
        hint += "旧版没有该命令时，可按 R25 固定哈希流程预置 OpenSSH 缓存。"
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.FAILED,
        error=task_failed_error(
            task.request_id, message, details={**details, "reason": reason}, hint=hint
        ),
    )


def _execution_result(
    task: TaskMessage,
    params: SshParams,
    outcome: SshOutcome,
    failure: FailureKind | None,
    details: dict[str, object],
) -> ResultMessage:
    data = _result_data(outcome)
    if failure is not None:
        details["failure_kind"] = failure
    data["details"] = details
    logger.info(
        "ssh_exec 结束",
        task_id=task.task_id,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        stdout_bytes=len(outcome.stdout.data),
        stderr_bytes=len(outcome.stderr.data),
        timed_out=outcome.timed_out,
    )
    error = None
    if failure == "timeout":
        details.update(timed_out=True, timeout_ms=params.timeout_ms)
        error = task_failed_error(task.request_id, "ssh 执行超时，已终止进程组", details=details)
    elif failure == "handshake_failed":
        error = task_failed_error(
            task.request_id,
            "ssh 握手协商失败",
            details=details,
            hint="可用 COGLINK_SSH_BIN 指向兼容的系统 OpenSSH，并检查 COGLINK_SSH_LEGACY。",
        )
    elif failure == "auth_failed":
        error = task_failed_error(task.request_id, "ssh 认证失败", details=details)
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.FAILED if error is not None else TaskOutcome.SUCCEEDED,
        data=data,
        error=error,
    )


__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_TIMEOUT_MS",
    "MAX_TIMEOUT_MS",
    "OUTPUT_LIMIT_BYTES",
    "SSH_EXEC",
    "ParamError",
    "SshParams",
    "build_argv",
    "parse_params",
    "ssh_exec_action",
]
