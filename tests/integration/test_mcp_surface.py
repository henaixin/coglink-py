"""R6 / P6-01：MCP 工具面的六条验收判据（`specs/R6-P6.md` §2）。

这些用例走**真实 stdio MCP 会话**（`mcp.client.stdio`）或真实的安装器合并逻辑，
不直接把 17 个工具名当常量断言。MCP-001/002/006 启动的是产品入口
`python -m coglink.client mcp`；MCP-005/008 调用的是安装器真实会写的两份客户端配置。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

from coglink.client.mcp_install import install_mcp
from coglink.client.tasks import LocalTaskStore
from coglink.client.waiter import TaskWaiter
from coglink.common.db import SingleWriter
from coglink.common.ids import new_request_id, new_task_id
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.tools import ToolName
from coglink.protocol.ws import ResultMessage, TaskOutcome

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ENV: dict[str, str] = {
    **os.environ,
    "PYTHONPATH": str(ROOT / "src"),
}

#: 17 个工具名的冻结清单（`03` §二~§四；本文件只从产品枚举取值）。
EXPECTED_TOOLS = {tool.value for tool in ToolName}


def _client_config(tmp_path: Path, *, ws_url: str = "ws://127.0.0.1:1/ws/v1/client") -> Path:
    """写一份最小的真实 client.yaml；center 不可达不影响 MCP 服务启动。"""
    state_dir = tmp_path / "state"
    workspace = tmp_path / "workspace"
    log_dir = tmp_path / "log"
    for directory in (state_dir, workspace, log_dir):
        directory.mkdir(parents=True, exist_ok=True)
    config = {
        "version": 1,
        "client": {"id": "client-lab", "name": "lab"},
        "center": {
            "ws_url": ws_url,
            "api_url": "http://127.0.0.1:1",
            "tls_verify": True,
        },
        "credentials": {"token_store": "inline", "token": "test-client-token"},
        "knowledge": {
            "node_id": "client-lab",
            "workspace": str(workspace),
            "state_dir": str(state_dir),
        },
        "logging": {"level": "error", "file": str(log_dir / "client.log")},
    }
    path = tmp_path / "client.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _server_params(
    config: Path,
    *,
    command: str | None = None,
    args_prefix: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> StdioServerParameters:
    if command is None and args_prefix is None:
        return StdioServerParameters(
            command=sys.executable,
            args=["-m", "coglink.client", "mcp", "--config", str(config)],
            env=SOURCE_ENV,
            cwd=str(ROOT),
        )
    assert command is not None and args_prefix is not None
    return StdioServerParameters(
        command=command,
        args=[*args_prefix, "mcp", "--config", str(config)],
        env=env or SOURCE_ENV,
        cwd=str(ROOT),
    )


@asynccontextmanager
async def _mcp_session(
    params: StdioServerParameters,
) -> AsyncIterator[ClientSession]:
    # errlog 需要有真实 fd（stdio_client 会取 stderr.fileno()）；用 /dev/null 吞掉重连告警。
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with (
            stdio_client(params, errlog=errlog) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session


# ---------------------------------------------------------------- MCP-001 / 002


async def test_mcp_001(tmp_path: Path) -> None:
    """MCP-001：真实 `tools/list` 恰好 17 个，名称与 `03` 完全一致。"""
    config = _client_config(tmp_path)
    async with _mcp_session(_server_params(config)) as session:
        listed = await session.list_tools()

    names = [tool.name for tool in listed.tools]
    assert len(names) == 17, f"期望 17 个工具，实际 {len(names)}：{names}"
    assert len(set(names)) == len(names), f"工具名重复：{names}"
    assert set(names) == EXPECTED_TOOLS, f"工具名与 03 不一致：{set(names) ^ EXPECTED_TOOLS}"
    # R7 / P7-01 回归：`exec` 只能作为 `ljb_call` 的 action，绝不能长成第 18 个工具。
    assert "ljb_exec" not in names, "ljb_exec 必须走 ljb_call(action=...)，不是独立工具"


async def test_mcp_002(tmp_path: Path) -> None:
    """MCP-002：连续多次 `tools/list` 结果稳定，无时有时无。"""
    config = _client_config(tmp_path)
    snapshots: list[tuple[str, ...]] = []
    async with _mcp_session(_server_params(config)) as session:
        for _ in range(5):
            listed = await session.list_tools()
            snapshots.append(tuple(tool.name for tool in listed.tools))

    assert all(snapshot == snapshots[0] for snapshot in snapshots), snapshots
    assert len(snapshots[0]) == 17
    assert set(snapshots[0]) == EXPECTED_TOOLS


# ---------------------------------------------------------------------- MCP-005


def test_mcp_005(tmp_path: Path) -> None:
    """MCP-005：Pi 条目写入 `timeout=3600`，不会被客户端 60 秒默认值截断。"""
    home = tmp_path / "home"
    pi = home / ".pi" / "agent" / "mcp.json"
    pi.parent.mkdir(parents=True)
    pi.write_text(
        json.dumps({"mcpServers": {"keep": {"command": "/bin/true"}}}, ensure_ascii=False),
        encoding="utf-8",
    )

    result = install_mcp(
        home=home,
        prefix=tmp_path / "prefix",
        binary=tmp_path / "bin" / "coglink-client",
        config=tmp_path / "client.yaml",
    )

    assert result.status == "configured", result.as_dict()
    entry = json.loads(pi.read_text(encoding="utf-8"))["mcpServers"]["coglink"]
    assert entry["timeout"] == 3600, entry
    assert entry["timeout"] > 60, "timeout 必须大于客户端 60 秒默认值"
    assert entry["exposure"] == "direct"
    # Pi 的 entry 不携带 TRAE 的毫秒键；两种口径不能混写。
    assert "START_MCP_TIMEOUT_MS" not in entry.get("env", {})


# ---------------------------------------------------------------------- MCP-006


async def test_mcp_006(tmp_path: Path) -> None:
    """MCP-006：direct 下 17 工具可见可直调；codemode 下脚本仍能发现工具。

    `codemode` 的“通过脚本发现”用独立 Python 脚本真正启动同一个 MCP server 后
    `tools/list`，而不是在主测试进程里复用会话——两边都拿不到工具才算失败。
    """
    config = _client_config(tmp_path)
    async with _mcp_session(_server_params(config)) as session:
        listed = await session.list_tools()
        assert len(listed.tools) == 17
        call: CallToolResult = await session.call_tool("ljb_devices", {})
        assert call.is_error is False, call
        assert call.content, "ljb_devices 必须有可读返回"

    script = tmp_path / "discover_tools.py"
    script.write_text(
        textwrap.dedent(
            """
            import asyncio, json, sys
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            async def main() -> None:
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "coglink.client", "mcp", "--config", sys.argv[1]],
                )
                async with stdio_client(params) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        print(json.dumps([tool.name for tool in tools.tools]))

            asyncio.run(main())
            """
        ),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(script), str(config)],
        cwd=ROOT,
        env=SOURCE_ENV,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert completed.returncode == 0, completed.stderr
    names = json.loads(completed.stdout.strip().splitlines()[-1])
    assert len(names) == 17, names
    assert set(names) == EXPECTED_TOOLS


# ---------------------------------------------------------------------- MCP-007


async def test_mcp_007(tmp_path: Path) -> None:
    """MCP-007：服务端先给 `E_TASK_UNKNOWN`；客户端超时只能落 unknown，不得记 failed。"""
    state_dir = tmp_path / "state"
    database = LocalTaskStore.database(state_dir)
    database.migrate()
    writer = SingleWriter(database, name="mcp-007-task-writer")
    await writer.start()
    try:
        store = LocalTaskStore(writer)
        waiter = TaskWaiter(store)

        # 1) 服务端 watchdog 的真实形状：result.outcome=unknown + error=E_TASK_UNKNOWN。
        task_id = new_task_id()
        request_id = new_request_id()
        await waiter.prepare(
            task_id=task_id,
            request_id=request_id,
            action="tcp_probe",
            params={"host": "10.0.0.20", "port": 443},
        )
        server_error = ErrorObject(
            code=ErrorCode.E_TASK_UNKNOWN,
            message="服务端在截止时间前未收到结果",
            retryable=False,
            source=ErrorSource.CENTER,
            request_id=request_id,
        )
        delivered = await waiter.deliver(
            ResultMessage(
                request_id=request_id,
                task_id=task_id,
                outcome=TaskOutcome.UNKNOWN,
                error=server_error,
            )
        )
        assert delivered is True
        outcome = await waiter.wait(task_id, request_id=request_id, timeout_seconds=1.0)
        assert outcome.error is None
        assert outcome.result is not None
        assert outcome.result.outcome is TaskOutcome.UNKNOWN
        assert outcome.result.error is not None
        assert outcome.result.error.code is ErrorCode.E_TASK_UNKNOWN
        task = await store.get(task_id)
        assert task is not None and task.status == "timeout_unknown", task

        # 2) 客户端自己的等待超时：错误码是 E_TASK_UNKNOWN，落盘也不能变 failed。
        local_task_id = new_task_id()
        local_request_id = new_request_id()
        await waiter.prepare(
            task_id=local_task_id,
            request_id=local_request_id,
            action="tcp_probe",
            params={"host": "10.0.0.21", "port": 443},
        )
        timed_out = await waiter.wait(
            local_task_id, request_id=local_request_id, timeout_seconds=0.01
        )
        assert timed_out.result is None
        assert timed_out.error is not None
        assert timed_out.error.code is ErrorCode.E_TASK_UNKNOWN
        assert timed_out.error.source is ErrorSource.LOCAL_CLIENT
        assert timed_out.error.retryable is False
        local_task = await store.get(local_task_id)
        assert local_task is not None
        assert local_task.status == "timeout_unknown", "超时不得被写成 failed"
    finally:
        await writer.close()


# ---------------------------------------------------------------------- MCP-008


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_mcp_008(tmp_path: Path) -> None:
    """MCP-008：Pi 与 TRAE 各自保留 `coglink` 条目，装两次互不覆盖。"""
    home = tmp_path / "home"
    pi = home / ".pi" / "agent" / "mcp.json"
    trae = home / ".trae" / "mcp.json"
    _write_json(
        pi,
        {"mcpServers": {"pi-keep": {"command": "/bin/true"}}, "piTheme": "dark"},
    )
    _write_json(
        trae,
        {"mcpServers": {"trae-keep": {"command": "/bin/false"}}, "traeTheme": "light"},
    )

    kwargs = {
        "home": home,
        "prefix": tmp_path / "prefix",
        "binary": tmp_path / "bin" / "coglink-client",
        "config": tmp_path / "client.yaml",
    }
    first = install_mcp(**kwargs)  # type: ignore[arg-type]
    after_first = {
        "pi": pi.read_text(encoding="utf-8"),
        "trae": trae.read_text(encoding="utf-8"),
    }
    second = install_mcp(**kwargs)  # type: ignore[arg-type]

    assert first.status == "configured", first.as_dict()
    assert second.status == "configured", second.as_dict()
    assert after_first == {
        "pi": pi.read_text(encoding="utf-8"),
        "trae": trae.read_text(encoding="utf-8"),
    }, "重复安装不得改写已经正确的两份配置"

    pi_payload = json.loads(pi.read_text(encoding="utf-8"))
    trae_payload = json.loads(trae.read_text(encoding="utf-8"))
    assert pi_payload["mcpServers"]["pi-keep"]["command"] == "/bin/true"
    assert trae_payload["mcpServers"]["trae-keep"]["command"] == "/bin/false"
    assert pi_payload["piTheme"] == "dark"
    assert trae_payload["traeTheme"] == "light"

    pi_entry = pi_payload["mcpServers"]["coglink"]
    trae_entry = trae_payload["mcpServers"]["coglink"]
    assert pi_entry["args"] == ["mcp"]
    assert pi_entry["timeout"] == 3600
    assert pi_entry["exposure"] == "direct"
    assert trae_entry["args"] == ["mcp"]
    assert trae_entry["env"]["START_MCP_TIMEOUT_MS"] == "60000"
    assert trae_entry["env"]["RUN_MCP_TIMEOUT_MS"] == "3600000"
    assert "timeout" not in trae_entry, "TRAE 的秒级 timeout 是 Pi 口径，不能串写"
    assert "exposure" not in trae_entry


__all__ = [
    "test_mcp_001",
    "test_mcp_002",
    "test_mcp_005",
    "test_mcp_006",
    "test_mcp_007",
    "test_mcp_008",
]
