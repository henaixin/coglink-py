from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from coglink.client import __main__ as client_main


class _Runtime:
    tools = ()
    kb_tools = ()
    sync_tools = ()

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error

    async def pump(self) -> None:
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()

    async def close(self) -> None:
        return None


class _Writer:
    async def close(self) -> None:
        return None


class _Server:
    async def run_stdio_async(self) -> None:
        return None


@pytest.mark.asyncio
async def test_serve_returns_when_stdio_finishes(monkeypatch) -> None:
    runtime = _Runtime()
    monkeypatch.setattr(client_main, "connect", lambda config: _connected(runtime))
    monkeypatch.setattr(client_main, "build_server", lambda *args: _Server())
    assert await asyncio.wait_for(client_main._serve(SimpleNamespace(), with_mcp=True), 10) == 0


@pytest.mark.asyncio
async def test_serve_propagates_pump_exception(monkeypatch) -> None:
    error = RuntimeError("pump failed")
    runtime = _Runtime(error)
    monkeypatch.setattr(client_main, "connect", lambda config: _connected(runtime))
    monkeypatch.setattr(client_main, "build_server", lambda *args: _Server())
    with pytest.raises(RuntimeError, match="pump failed"):
        await client_main._serve(SimpleNamespace(), with_mcp=True)


def test_frozen_startup_skips_reaping_without_bundle_lock(monkeypatch, capsys) -> None:
    import coglink.client.reap as reap

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(reap, "claim_bundle", lambda: None)
    reap_call = Mock()
    monkeypatch.setattr(reap, "reap_stale_bundles", reap_call)
    monkeypatch.setattr(sys, "argv", ["coglink-client", "--version"])

    # `--version` 走 argparse 的 action="version"，正常路径就是 SystemExit(0)。
    with pytest.raises(SystemExit) as exc:
        client_main.main(["--version"])
    assert exc.value.code == 0
    reap_call.assert_not_called()
    assert "未取得 client 解包目录锁" in capsys.readouterr().err


async def _connected(runtime: _Runtime) -> tuple[_Runtime, _Writer]:
    return runtime, _Writer()
