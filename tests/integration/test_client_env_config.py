"""R6 回归：安装器写入的 `COGLINK_CONFIG` 必须真的被 `coglink-client mcp` 读到。

验收发现的真 bug：安装器在 MCP 条目里写
`env: {COGLINK_CONFIG: <安装路径>/client.yaml}`，但二进制只认 `--config` 或默认路径，
装到非默认路径的用户一拉起 MCP 就找不到配置。

这里走真实 stdio MCP 会话：只给环境变量、不传 `--config`，仍要能列出 17 个工具。
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ENV: dict[str, str] = {
    **os.environ,
    "PYTHONPATH": str(ROOT / "src"),
}


def _client_config(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    log = tmp_path / "log"
    for directory in (state, workspace, log):
        directory.mkdir(parents=True, exist_ok=True)
    raw = {
        "version": 1,
        "client": {"id": "client-r6-env", "name": "r6-env"},
        "center": {
            "ws_url": "ws://127.0.0.1:1/ws/v1/client",
            "api_url": "http://127.0.0.1:1",
        },
        "credentials": {"token_store": "inline", "token": "test-client-token"},
        "knowledge": {
            "node_id": "client-r6-env",
            "workspace": workspace.as_posix(),
            "state_dir": state.as_posix(),
        },
        "logging": {"level": "error", "file": (log / "client.log").as_posix()},
    }
    path = tmp_path / "client.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


@asynccontextmanager
async def _mcp_session(params: StdioServerParameters) -> AsyncIterator[ClientSession]:
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with (
            stdio_client(params, errlog=errlog) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session


async def test_mcp_starts_from_env_config_without_config_arg(tmp_path: Path) -> None:
    config = _client_config(tmp_path)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "coglink.client", "mcp"],
        env={
            **SOURCE_ENV,
            "COGLINK_CONFIG": str(config),
            # 默认路径故意指向不存在的 HOME：没有环境变量就必须起不来。
            "HOME": str(tmp_path / "empty-home"),
        },
        cwd=str(ROOT),
    )

    async with _mcp_session(params) as session:
        listed = await session.list_tools()

    assert len(listed.tools) == 17


async def test_explicit_config_wins_over_env(tmp_path: Path) -> None:
    config = _client_config(tmp_path)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "coglink.client", "mcp", "--config", str(config)],
        env={
            **SOURCE_ENV,
            "COGLINK_CONFIG": str(tmp_path / "does-not-exist.yaml"),
            "HOME": str(tmp_path / "empty-home"),
        },
        cwd=str(ROOT),
    )

    async with _mcp_session(params) as session:
        listed = await session.list_tools()

    assert len(listed.tools) == 17
