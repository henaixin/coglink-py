"""R7 / P7-01：`exec` 动作的参数、退出码、超时杀进程组与输出截断。

`exec` 是 `ljb_call(action="exec", params=…)` 的一个 action，不是新 MCP 工具
（17 个工具的判据见 `tests/integration/test_mcp_surface.py::test_mcp_001`）。

本文件只测 edge 侧的纯执行入口，不经过 center：
- 成功与**非零退出**都必须返回完整结果——退出码是执行结果，不是任务错误；
- 超时必须杀掉**整个进程组**，否则 `sleep` 之类的子进程会继续活着；
- stdout / stderr 各自只保留前 64 KiB，超出必须置 `*_truncated`；
- 参数不合法走 `E_INVALID_PARAMS`；
- `command` 不得以明文进入日志。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.log import configure_logging
from coglink.edge.exec import (
    DEFAULT_TIMEOUT_MS,
    MAX_TIMEOUT_MS,
    OUTPUT_LIMIT_BYTES,
    ParamError,
    exec_action,
    parse_params,
)
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="exec",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> ProgressSink:
    async def _discard(message: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_discard)


async def _run(params: dict[str, object]) -> ResultMessage:
    return await exec_action(_task(params), _sink())


def test_defaults_and_upper_bound_are_part_of_the_contract() -> None:
    """默认 30 s；上限 600 s；输出窗口 64 KiB。"""
    assert DEFAULT_TIMEOUT_MS == 30_000
    assert MAX_TIMEOUT_MS == 600_000
    assert OUTPUT_LIMIT_BYTES == 64 * 1024

    parsed = parse_params({"command": "echo hi"})
    assert parsed.shell is True, "shell 默认 true"
    assert parsed.timeout_ms == DEFAULT_TIMEOUT_MS
    assert parsed.cwd is None


def test_timeout_above_the_cap_is_clamped_not_rejected() -> None:
    """越界按上限截断，不报错——这是契约里唯一允许的「静默修正」。"""
    assert parse_params({"command": "echo hi", "timeout_ms": MAX_TIMEOUT_MS + 1}).timeout_ms == (
        MAX_TIMEOUT_MS
    )
    assert parse_params({"command": "echo hi", "timeout_ms": 10**9}).timeout_ms == MAX_TIMEOUT_MS


@pytest.mark.parametrize("value", [0, -1, "30000", 1.5, True])
def test_invalid_timeout_is_invalid_params(value: object) -> None:
    with pytest.raises(ParamError):
        parse_params({"command": "echo hi", "timeout_ms": value})


@pytest.mark.parametrize("command", ["", "   ", None, 42])
def test_empty_or_non_string_command_is_invalid_params(command: object) -> None:
    params: dict[str, object] = {}
    if command is not None:
        params["command"] = command
    with pytest.raises(ParamError):
        parse_params(params)


async def test_success_captures_both_streams_and_exit_code() -> None:
    result = await _run({"command": "printf out; printf err >&2; exit 0"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["exit_code"] == 0
    assert result.data["stdout"] == "out"
    assert result.data["stderr"] == "err"
    assert result.data["stdout_truncated"] is False
    assert result.data["stderr_truncated"] is False
    assert result.data["timed_out"] is False
    assert isinstance(result.data["duration_ms"], int)
    assert result.data["duration_ms"] >= 0
    assert set(result.data) == {
        "exit_code",
        "stdout",
        "stderr",
        "stdout_truncated",
        "stderr_truncated",
        "duration_ms",
        "timed_out",
    }


async def test_nonzero_exit_is_a_successful_execution() -> None:
    """退出码是命令的结果，不是任务失败；和 `tcp_probe` 的 `connected=false` 同口径。"""
    result = await _run({"command": "exit 7"})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.error is None
    assert result.data is not None
    assert result.data["exit_code"] == 7


def test_windows_ansi_output_falls_back_on_replacement_char(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 控制台按 ANSI 代码页输出时，UTF-8 解出的替换符要回退重解一次。"""
    from coglink.edge import exec as exec_module

    raw = "配置成功".encode("gbk")
    assert "\ufffd" in raw.decode("utf-8", errors="replace"), "前提：UTF-8 解不出来"

    monkeypatch.setattr(exec_module, "IS_WINDOWS", True)
    assert exec_module._decode_output(raw) == "配置成功"

    # 截断切开的多字节字符只在末尾；这是截断，不是乱码，必须保留有效前缀。
    truncated = "配置".encode()[:-1]
    assert "\ufffd" in truncated.decode("utf-8", errors="replace")
    assert exec_module._decode_output(truncated) == "配"

    monkeypatch.setattr(exec_module, "IS_WINDOWS", False)
    assert exec_module._decode_output(raw) == raw.decode("utf-8", errors="replace")


@pytest.mark.skipif(os.name == "nt", reason="进程组语义用 POSIX 验证")
async def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    """超时杀掉整个进程组：孙进程不再有机会落文件。"""
    marker = tmp_path / "leaked"
    # 外层 /bin/sh 再起一层 sh；只杀直接子进程时，内层 sleep/touch 会活下来。
    command = f"/bin/sh -c 'sleep 0.8; touch {marker}'"

    result = await _run({"command": command, "timeout_ms": 100})

    assert result.outcome is TaskOutcome.FAILED, "超时是明确执行失败"
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_FAILED
    assert result.data is not None
    assert result.data["timed_out"] is True
    assert result.data["exit_code"] != 0

    # 若只杀了外层 shell，内层 sh 会在 0.8 s 后 touch 出这个文件。
    await asyncio.sleep(1.0)
    assert not marker.exists(), "进程组没有被完整终止，孙进程漏了出来"


@pytest.mark.skipif(os.name == "nt", reason="本用例的脚本引号按 POSIX shell 写")
async def test_output_is_capped_per_stream_and_flagged() -> None:
    script = "import sys;sys.stdout.write('a'*70000);sys.stderr.write('b'*70000)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await _run({"command": command})

    assert result.data is not None
    assert result.data["stdout"] == "a" * OUTPUT_LIMIT_BYTES
    assert result.data["stderr"] == "b" * OUTPUT_LIMIT_BYTES
    assert result.data["stdout_truncated"] is True
    assert result.data["stderr_truncated"] is True


@pytest.mark.skipif(os.name == "nt", reason="pwd 与路径分隔符按 POSIX 写")
async def test_cwd_is_honored(tmp_path: Path) -> None:
    result = await _run({"command": "pwd", "cwd": str(tmp_path)})

    assert result.data is not None
    assert result.data["exit_code"] == 0
    assert Path(str(result.data["stdout"]).strip()).resolve() == tmp_path.resolve()


@pytest.mark.skipif(os.name == "nt", reason="直接执行路径按 POSIX 的 shlex 写")
async def test_shell_false_executes_without_a_shell() -> None:
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote('print(123)')}"

    result = await _run({"command": command, "shell": False})

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data is not None
    assert result.data["stdout"].strip() == "123"


async def test_command_is_not_logged_in_plaintext(tmp_path: Path) -> None:
    """`05` §二 末条：日志里只能出现命令的长度或哈希。"""
    marker = "P7-01-command-secret-marker"
    configure_logging(component="edge-exec-test", level="info", log_dir=tmp_path / "log")

    result = await _run({"command": f"echo {marker}"})

    assert result.data is not None
    assert result.data["stdout"].strip() == marker, "命令确实执行了"
    for handler in logging.getLogger("coglink").handlers:
        handler.flush()
    log_text = (tmp_path / "log" / "edge-exec-test.log").read_text(encoding="utf-8")
    assert marker not in log_text, "命令明文进了日志"
    assert "command_length" in log_text, "至少要留下长度或哈希供排障"


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    """避免本文件的 `configure_logging` 影响后续用例的日志出口。"""
    yield
    logger = logging.getLogger("coglink")
    for handler in list(logger.handlers):
        if getattr(handler, "_coglink_owned", False):
            logger.removeHandler(handler)
            handler.close()
