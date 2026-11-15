"""`exec` 动作：在 edge 上执行一条命令并回报退出码与两个输出流（R7 / P7-01）。

**它是 `ljb_call(action="exec", params=…)` 的一个 action，不是新的 MCP 工具。**
17 个工具的冻结判据见 `tests/contract/test_tools_exist.py` 与
`tests/integration/test_mcp_surface.py::test_mcp_001`。

契约（本模块唯一对外语义）：

- `command` 必填非空；`cwd` / `timeout_ms` / `shell` 可选；
- `timeout_ms` 默认 30 s、上限 600 s，**超出上限按上限截断而不是报错**；非整数或 ≤0
  才是 `E_INVALID_PARAMS`；
- stdout / stderr 各保留**前 64 KiB**，超出置各自的 `*_truncated`，不静默丢弃；
- 超时**杀整个进程组**：POSIX 用 `start_new_session=True` + `os.killpg`，Windows 用
  `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`。只杀直接子进程会漏掉 `sh -c "sleep …"` 的孙进程；
- 命令退出码非零是**执行结果**，不是任务失败（与 `tcp_probe` 的 `connected=false` 同口径）；
- `command` 不得以明文进日志（`05` §二 末条），只记长度与 SHA-256。

平台差异全部收在本模块：`_argv`、`_spawn`、`_kill_process_group` 三处。
runner / 协议层不认识 `/bin/sh`、`cmd.exe` 或 `taskkill`。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Final

from coglink.common.log import get_logger
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

logger = get_logger(__name__)

#: 动作名，与 `LANE_BY_ACTION` / center 的 `SUPPORTED_ACTIONS` 一致。
EXEC: Final = "exec"

#: `timeout_ms` 缺省值与上限。
DEFAULT_TIMEOUT_MS: Final = 30_000
MAX_TIMEOUT_MS: Final = 600_000

#: 每个输出流最多回传的字节数（stdout 与 stderr 各自计算）。
OUTPUT_LIMIT_BYTES: Final = 64 * 1024

#: 读管道时每次取多少；与输出上限一致，既不会一次读爆内存，也不会频繁唤醒。
_READ_CHUNK_BYTES: Final = 64 * 1024

#: 平台分支只在这里判一次；`_spawn` / `_kill_process_group` 共用。
_IS_WINDOWS: Final = os.name == "nt"

#: `subprocess.CREATE_NEW_PROCESS_GROUP` 只在 Windows 的 typeshed/运行时里存在，
#: 用 `getattr` 取值让同一条 mypy 检查也能在 Linux 上通过。
_CREATE_NEW_PROCESS_GROUP: Final = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


# --------------------------------------------------------------------- 参数


class ParamError(ValueError):
    """参数不合法。携带一句人读说明，直接进 `E_INVALID_PARAMS` 的 message。"""


@dataclass(frozen=True, slots=True)
class ExecParams:
    """校验后的执行参数。`cwd=None` 表示沿用 edge 进程的工作目录。"""

    command: str
    cwd: str | None
    timeout_ms: int
    shell: bool


def _parse_command(params: dict[str, object]) -> str:
    raw = params.get("command")
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError("command 必须是非空字符串")
    if "\x00" in raw:
        raise ParamError("command 不能包含 NUL 字符")
    return raw


def _parse_cwd(params: dict[str, object]) -> str | None:
    raw = params.get("cwd")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError("cwd 必须是非空字符串")
    return raw


def _parse_timeout_ms(params: dict[str, object]) -> int:
    raw = params.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    # bool 是 int 的子类，`True` 会被当成 1 ms——显式排掉。
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("timeout_ms 必须是整数毫秒")
    if raw <= 0:
        raise ParamError(f"timeout_ms 必须为正，实际 {raw}")
    # 契约：越界按上限截断，不报错。
    return min(raw, MAX_TIMEOUT_MS)


def _parse_shell(params: dict[str, object]) -> bool:
    raw = params.get("shell", True)
    if not isinstance(raw, bool):
        raise ParamError("shell 必须是布尔值")
    return raw


def parse_params(params: dict[str, object]) -> ExecParams:
    """解析并校验参数。任何不合规都抛 `ParamError`。"""
    return ExecParams(
        command=_parse_command(params),
        cwd=_parse_cwd(params),
        timeout_ms=_parse_timeout_ms(params),
        shell=_parse_shell(params),
    )


# --------------------------------------------------------------------- 错误对象


def invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"exec 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint='形如 {"command": "uname -a", "timeout_ms": 30000}',
    )


def task_failed_error(
    request_id: str, message: str, *, details: dict[str, object] | None = None
) -> ErrorObject:
    """命令明确执行失败（含超时被终止）。`E_TASK_FAILED` 不可自动重试。"""
    return ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message=message,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        details=details,
    )


# --------------------------------------------------------------------- 平台分支


def _argv(params: ExecParams) -> list[str]:
    """把参数转成 `create_subprocess_exec` 的 argv。

    `shell=true`：POSIX 用 `/bin/sh -c`，Windows 用 `cmd.exe /c`。
    `shell=false`：按 shell 词法切成 argv 直接执行；解析失败一律算参数非法。
    """
    try:
        if params.shell:
            if _IS_WINDOWS:
                comspec = os.environ.get("COMSPEC") or "cmd.exe"
                return [comspec, "/c", params.command]
            return ["/bin/sh", "-c", params.command]
        argv = shlex.split(params.command, posix=not _IS_WINDOWS)
    except ValueError as exc:
        raise ParamError(f"shell=false 时命令无法解析：{exc}") from exc
    if not argv:
        raise ParamError("shell=false 时命令不能为空")
    return argv


async def _spawn(argv: list[str], cwd: str | None) -> asyncio.subprocess.Process:
    """起子进程。POSIX 建新会话（= 新进程组），Windows 建新进程组。"""
    if _IS_WINDOWS:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            creationflags=_CREATE_NEW_PROCESS_GROUP,
        )
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        start_new_session=True,
    )


async def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """超时后的最后手段：连子进程带孙进程一起杀掉。

    POSIX 用 `os.killpg(process.pid, …)`：`start_new_session=True` 保证 pid 就是
    进程组 id，即使组长已经先退出，组里活着的成员仍能被找到。
    Windows 用 `taskkill /T /F` 才不会漏掉 `cmd.exe` 下面的进程树。
    """
    if _IS_WINDOWS:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(process.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        except OSError:
            # taskkill 不存在或启动失败：退化为只杀直接子进程，至少不留本进程。
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        return

    with contextlib.suppress(ProcessLookupError, PermissionError):
        # 进程/进程组已经消失：没有可杀的，不是错误。
        os.killpg(process.pid, signal.SIGKILL)


# --------------------------------------------------------------------- 输出捕获


@dataclass(frozen=True, slots=True)
class StreamCapture:
    """一个输出流的截断结果。`data` 是前 `OUTPUT_LIMIT_BYTES` 字节。"""

    data: bytes
    truncated: bool


async def _capture(stream: asyncio.StreamReader | None, limit: int) -> StreamCapture:
    """读干一个管道，只留前 `limit` 字节。

    **必须继续读到底**：只读够就停会让子进程在写满管道后阻塞，任务永远不结束。
    超出部分直接丢弃，但 `truncated` 要置真——不静默丢。
    """
    if stream is None:  # pragma: no cover - PIPE 已保证两个流都存在
        return StreamCapture(data=b"", truncated=False)

    kept = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        remaining = limit - len(kept)
        if remaining > 0:
            kept.extend(chunk[:remaining])
        if len(chunk) > max(remaining, 0):
            truncated = True
    return StreamCapture(data=bytes(kept), truncated=truncated)


def _decode(data: bytes) -> str:
    """按 UTF-8 解码；截断可能切开多字节字符，用替换符而不是抛异常。"""
    return data.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class ExecOutcome:
    """执行结果的纯数据视图，便于单测直接断言，不依赖协议模型。"""

    exit_code: int
    stdout: StreamCapture
    stderr: StreamCapture
    duration_ms: int
    timed_out: bool


async def _execute(params: ExecParams) -> ExecOutcome:
    """起进程 → 读两个流 → 到点杀进程组 → 返回结果。"""
    argv = _argv(params)
    started = time.monotonic()
    process = await _spawn(argv, params.cwd)

    stdout_task = asyncio.create_task(
        _capture(process.stdout, OUTPUT_LIMIT_BYTES), name="coglink-exec-stdout"
    )
    stderr_task = asyncio.create_task(
        _capture(process.stderr, OUTPUT_LIMIT_BYTES), name="coglink-exec-stderr"
    )

    timed_out = False
    try:
        await asyncio.wait_for(process.wait(), timeout=params.timeout_ms / 1000)
    except TimeoutError:
        timed_out = True
        await _kill_process_group(process)
        # 杀完必须回收，避免留下僵尸进程。
        await process.wait()
    except asyncio.CancelledError:
        # runner/进程收尾时取消任务：同样要带走整个进程组，不能留孤儿。
        await _kill_process_group(process)
        with contextlib.suppress(ProcessLookupError):
            await process.wait()
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise

    stdout = await stdout_task
    stderr = await stderr_task
    return ExecOutcome(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
        duration_ms=max(int((time.monotonic() - started) * 1000), 0),
        timed_out=timed_out,
    )


# --------------------------------------------------------------------- handler


def _result_data(outcome: ExecOutcome) -> dict[str, object]:
    return {
        "exit_code": outcome.exit_code,
        "stdout": _decode(outcome.stdout.data),
        "stderr": _decode(outcome.stderr.data),
        "stdout_truncated": outcome.stdout.truncated,
        "stderr_truncated": outcome.stderr.truncated,
        "duration_ms": outcome.duration_ms,
        "timed_out": outcome.timed_out,
    }


def _log_params(params: ExecParams) -> None:
    """只记长度与哈希；`command` 明文绝不进日志（`05` §二 末条）。"""
    logger.info(
        "exec 开始",
        command_length=len(params.command),
        command_sha256=hashlib.sha256(params.command.encode("utf-8")).hexdigest(),
        timeout_ms=params.timeout_ms,
        shell=params.shell,
    )


async def exec_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`exec` 的 handler。参数错、起不来、超时都折成结果帧，不向 runner 抛异常。"""
    try:
        params = parse_params(task.params)
    except ParamError as exc:
        logger.info("exec 参数非法", task_id=task.task_id, detail=str(exc))
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=invalid_params_error(task.request_id, str(exc)),
        )

    _log_params(params)
    await sink.report("running", f"{len(params.command)} bytes")

    try:
        outcome = await _execute(params)
    except ParamError as exc:
        # shell=false 的命令解析在 `_argv` 里才发生，仍归参数错误。
        logger.info("exec 参数非法", task_id=task.task_id, detail=str(exc))
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=invalid_params_error(task.request_id, str(exc)),
        )
    except asyncio.CancelledError:
        raise
    except OSError as exc:
        # 不记录异常文本：它可能带上程序名（命令的一部分）。类型名足够定位。
        logger.error(
            "exec 无法启动",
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
                "命令无法启动",
                details={"reason": type(exc).__name__},
            ),
        )

    data = _result_data(outcome)
    logger.info(
        "exec 结束",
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
        # 契约里点名的 `E_TASK_TIMEOUT` 不在冻结的 46 个错误码中（`03` §五）；
        # 为不新增错误码，超时归入「明确执行且失败」的 `E_TASK_FAILED`，
        # 用 `details.timed_out` 与结果里的 `timed_out` 字段区分原因。
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            data=data,
            error=task_failed_error(
                task.request_id,
                "命令执行超时，已终止进程组",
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
    "DEFAULT_TIMEOUT_MS",
    "EXEC",
    "MAX_TIMEOUT_MS",
    "OUTPUT_LIMIT_BYTES",
    "ExecOutcome",
    "ExecParams",
    "ParamError",
    "StreamCapture",
    "exec_action",
    "parse_params",
]
