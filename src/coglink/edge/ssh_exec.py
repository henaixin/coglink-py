"""`ssh_exec` 动作：在远端主机执行一条命令并回报退出码与两个输出流（R7 / P7-02）。

**它是 `ljb_call(action="ssh_exec", params=…)` 的一个 action，不是新的 MCP 工具。**
17 个工具的冻结判据见 `tests/contract/test_tools_exist.py` 与
`tests/integration/test_mcp_surface.py::test_mcp_001`。

实现方案：**系统 `ssh` 子进程**（`uv.lock` 没有 paramiko，本轮不新增依赖）。
OpenSSH 的选项承担鉴权、主机密钥校验与连接超时；本模块只负责参数校验、argv 组装、
密码通道与子进程收尾。

安全边界（按任务书与 `05`）：

- 主机密钥默认 `StrictHostKeyChecking=accept-new`：新主机可连并写入 known_hosts，
  主机密钥变化一律拒绝，**不存在「不校验就连接」的分支**；
- 密码通过 `SSH_ASKPASS` 指向的临时脚本 + 环境变量传递，**argv 里永远没有密码明文**
  （进程列表可见的是 argv，不是环境）；
- 命令与密码都不进日志，只记长度与 SHA-256（`05` §二 末条）；
- 超时杀整个进程组（复用 `edge/process.py`），输出各保留前 64 KiB。

平台差异（askpass 脚本后缀与内容）只在本模块的 `_askpass_environment` 一处。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from coglink.common.log import get_logger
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

#: 允许覆盖 ssh 可执行文件的环境变量（测试与受限环境用；不写入配置面）。
SSH_BINARY_ENV: Final = "COGLINK_SSH_BIN"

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
    request_id: str, message: str, *, details: dict[str, object] | None = None
) -> ErrorObject:
    """明确执行失败（含超时被终止）。`E_TASK_FAILED` 不可自动重试。"""
    return ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message=message,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        details=details,
    )


# --------------------------------------------------------------------- 平台分支


def _ssh_executable() -> str:
    """ssh 可执行文件。默认取 PATH 里的 `ssh`，测试可经环境变量替换。"""
    return os.environ.get(SSH_BINARY_ENV) or "ssh"


def _connect_timeout_s(timeout_ms: int) -> int:
    """ssh 的 `ConnectTimeout` 以秒为单位，向上取整且至少 1 秒。"""
    return max(1, (timeout_ms + 999) // 1000)


def build_argv(params: SshParams) -> list[str]:
    """把参数转成 `ssh` 的 argv。**密码永远不进这里。**"""
    argv = [
        _ssh_executable(),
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
    argv += ["-p", str(params.port), f"{params.username}@{params.host}", params.command]
    return argv


@contextlib.contextmanager
def _askpass_environment(password: str | None) -> Iterator[dict[str, str]]:
    """构造子进程环境；有密码时写一个只读一次的 askpass 脚本。

    脚本内容只引用环境变量 `COGLINK_SSH_PASSWORD`，自身不含密码；用完即删。
    POSIX 用 `sh` 脚本，Windows 用 `.bat`。这是本模块唯一的平台分支。
    """
    env = dict(os.environ)
    if password is None:
        yield env
        return

    suffix = ".bat" if IS_WINDOWS else ".sh"
    fd, path = tempfile.mkstemp(prefix="coglink-askpass-", suffix=suffix)
    try:
        script = (
            "@echo off\r\necho %COGLINK_SSH_PASSWORD%\r\n"
            if IS_WINDOWS
            else "#!/bin/sh\nprintf '%s\\n' \"$COGLINK_SSH_PASSWORD\"\n"
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(script)
        os.chmod(path, 0o700)
        env.update(
            {
                "SSH_ASKPASS": path,
                "SSH_ASKPASS_REQUIRE": "force",
                # OpenSSH 历史上要求 DISPLAY 存在才走 askpass；给个占位值即可。
                "DISPLAY": env.get("DISPLAY") or ":0",
                PASSWORD_ENV: password,
            }
        )
        yield env
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


# --------------------------------------------------------------------- 执行


@dataclass(frozen=True, slots=True)
class SshOutcome:
    """执行结果的纯数据视图，便于单测直接断言。"""

    exit_code: int
    stdout: StreamCapture
    stderr: StreamCapture
    duration_ms: int
    timed_out: bool


async def _execute(params: SshParams) -> SshOutcome:
    """起 ssh → 读两个流 → 到点杀进程组 → 返回结果。"""
    argv = build_argv(params)
    started = time.monotonic()

    with _askpass_environment(params.password) as env:
        process = await spawn(argv, env=env)
        stdout_task = asyncio.create_task(
            capture(process.stdout, OUTPUT_LIMIT_BYTES), name="coglink-ssh-stdout"
        )
        stderr_task = asyncio.create_task(
            capture(process.stderr, OUTPUT_LIMIT_BYTES), name="coglink-ssh-stderr"
        )

        timed_out = False
        try:
            await asyncio.wait_for(process.wait(), timeout=params.timeout_ms / 1000)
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

    try:
        outcome = await _execute(params)
    except asyncio.CancelledError:
        raise
    except OSError as exc:
        # 不记录异常文本：它可能带上可执行文件路径之外的信息；类型名足够定位。
        logger.error(
            "ssh_exec 无法启动",
            task_id=task.task_id,
            error_type=type(exc).__name__,
            command_length=len(params.command),
        )
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=task_failed_error(
                task.request_id,
                "ssh 无法启动",
                details={"reason": type(exc).__name__},
            ),
        )

    data = _result_data(outcome)
    logger.info(
        "ssh_exec 结束",
        task_id=task.task_id,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        stdout_bytes=len(outcome.stdout.data),
        stderr_bytes=len(outcome.stderr.data),
        stdout_truncated=outcome.stdout.truncated,
        stderr_truncated=outcome.stderr.truncated,
        timed_out=outcome.timed_out,
    )

    if outcome.timed_out:
        # 冻结的 46 个错误码里没有 `E_TASK_TIMEOUT`（`03` §五）；沿用 `exec` 的口径：
        # 归 `E_TASK_FAILED`，用 `details.timed_out` 与结果字段区分原因。
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            data=data,
            error=task_failed_error(
                task.request_id,
                "ssh 执行超时，已终止进程组",
                details={"timed_out": True, "timeout_ms": params.timeout_ms},
            ),
        )

    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data=data,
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
