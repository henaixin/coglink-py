"""R16-6：登录会话缓存、无会话错误码、设备被移除提示。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from coglink.actions import crip_call
from coglink.client.mcp_server import LjbTools
from coglink.client.sessions import SessionTable


def _params() -> crip_call.CallParams:
    return crip_call.CallParams(
        op="call",
        base_url="http://platform.test",
        username="operator",
        password="secret",
        timeout_ms=1000,
    )


def test_login_is_cached_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """两次连续调用复用同一会话，只应发生一次 GET public_key + POST login。"""
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/um/get_public_key":
            return httpx.Response(200, json={"public_key": "fake"})
        return httpx.Response(200, json={"errorCode": 0, "user_token": "token-1"})

    monkeypatch.setattr(crip_call.sm2, "sm2_encrypt_b64", lambda key, password: "cipher")
    crip_call._login_cache.clear()

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await crip_call._login_cached(client, _params(), "ua")
            await crip_call._login_cached(client, _params(), "ua")

    asyncio.run(run())

    assert paths.count("/um/get_public_key") == 1
    assert paths.count("/um/user/login") == 1


def test_no_session_target_edge_is_session_error() -> None:
    """T-02：没有会话时必须是会话类错误，不能报 E_TASK_NOT_STARTED。"""
    tools = LjbTools(sessions=SessionTable())
    result = asyncio.run(tools.ljb_call(action="tcp_probe", args={"target": "edge"}))
    code = str(result["error"]["code"])
    assert code == "E_SESSION_EXPIRED"
    assert code != "E_TASK_NOT_STARTED"


def test_device_removed_advises_re_enroll() -> None:
    """T-03：center purge 后给出 run_enroll，并提示重新 enroll。"""

    async def executor(conn_id: str, action: str, params: dict, timeouts: dict) -> dict:
        return {
            "error": {
                "code": "E_DEVICE_NOT_FOUND",
                "message": "设备不存在或未登记",
                "retryable": True,
            }
        }

    table = SessionTable()
    table.open(conn_id="c-edge", device_id="dev-a", device_name="edge-01")
    table.mark_ready("c-edge")
    tools = LjbTools(sessions=table, executor=executor)
    result = asyncio.run(tools.ljb_call(action="tcp_probe", args={"target": "edge"}))
    error = result["error"]
    assert error["next_action"] == "run_enroll"
    assert "重新 enroll" in str(error["hint"])
