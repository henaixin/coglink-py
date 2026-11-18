"""P13-001~007: `crip_call` 的 `op=batch` 顺序批量（§1.1）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx

from coglink.actions import crip_call
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ProgressMessage, TaskMessage

_CONFIGS = "/vam/stream/job/combination/configs"

_THRESHOLD: dict[str, Any] = {
    "type": "param",
    "name": "params",
    "vals": [{"type": "float", "name": "det_th", "vals": [0.4]}],
}


def _call(path: str, method: str = "GET") -> dict[str, object]:
    return {"op": "call", "method": method, "path": path}


def _threshold() -> dict[str, object]:
    return {
        "op": "threshold",
        "job_id": "job-1",
        "algorithm_id": 7,
        "patches": [{"name": "det_th", "vals": [0.5]}],
    }


def _params(items: list[dict[str, object]], **overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "batch",
        "base_url": "https://camera.example.com",
        "username": "operator",
        "password": "s3cret",
        "target": "edge",
        "confirmed": True,
        "items": items,
    }
    params.update(overrides)
    return params


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="crip_call",
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=1_800_000,
        stale_ttl_ms=60_000,
    )


def _sink() -> ProgressSink:
    async def _discard(message: ProgressMessage) -> None:
        return None

    return ProgressSink(task_id=new_task_id(), send=_discard)


def _run(monkeypatch, params: dict[str, object], handler) -> object:
    transport = httpx.MockTransport(handler)

    def _build_client(timeout_ms: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async def _login(client: httpx.AsyncClient, parsed, user_agent: str) -> httpx.Response:
        return httpx.Response(200, json={"user_token": "userToken=TEST"})

    monkeypatch.setattr(crip_call, "build_client", _build_client)
    monkeypatch.setattr(crip_call, "_login_exchange", _login)
    return asyncio.run(crip_call.crip_call_action(_task(params), _sink()))


class _Gateway:
    """Records every business request; serves a threshold config and canned replies."""

    def __init__(self, *, statuses: dict[str, int] | None = None, body_pad: int = 0) -> None:
        self.statuses = statuses or {}
        self.body_pad = body_pad
        self.seen: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append((request.method, path))
        if path == _CONFIGS:
            if request.method == "GET":
                row = {
                    "algorithm_id": 7,
                    "threshold_v4": json.dumps(_THRESHOLD, ensure_ascii=False),
                }
                return httpx.Response(200, json={"data": [row]})
            return httpx.Response(200, json={"errorCode": 0})
        status = self.statuses.get(path, 200)
        payload: dict[str, object] = {"errorCode": 0}
        if self.body_pad:
            payload["data"] = {"blob": "x" * self.body_pad}
        return httpx.Response(status, json=payload)


def test_item_count_bounds(monkeypatch) -> None:
    """P13-001: 0 条与 21 条都拒，且一条请求都不发。"""
    gateway = _Gateway()
    for items in ([], [_call("/usm/camera/list") for _ in range(21)]):
        result = _run(monkeypatch, _params(items), gateway.handler)
        assert result.error is not None
        assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert gateway.seen == []


def test_r2_item_rejected_upfront(monkeypatch) -> None:
    """P13-002: items 含 R2（DELETE 或 /run）→ 整批拒绝，零请求。"""
    gateway = _Gateway()
    for second in (
        _call("/usm/camera/deletes", "DELETE"),
        _call("/vam/stream/job/run", "POST"),
    ):
        items = [_call("/usm/camera/change", "PUT"), second]
        result = _run(monkeypatch, _params(items), gateway.handler)

        assert result.error is not None
        assert result.error.code is ErrorCode.E_INVALID_PARAMS
        assert "批量不允许 R2" in result.error.message
        assert "第 2 条" in result.error.message
    assert gateway.seen == []


def test_sequential_order(monkeypatch) -> None:
    """P13-003: 严格顺序——第 1 条处理期间第 2 条不得开始（并发实现会红）。"""
    state: dict[str, object] = {"in_flight": 0, "max_in_flight": 0, "order": []}
    second_started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        order = state["order"]
        assert isinstance(order, list)
        order.append(request.url.path)
        state["in_flight"] = int(state["in_flight"]) + 1
        state["max_in_flight"] = max(int(state["max_in_flight"]), int(state["in_flight"]))
        if len(order) >= 2:
            second_started.set()
        # 顺序实现下第二条永远不来，等 0.3s 后放行；并发实现下这里会等到第二条。
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(second_started.wait(), timeout=0.3)
        state["in_flight"] = int(state["in_flight"]) - 1
        return httpx.Response(200, json={"errorCode": 0})

    items = [_call("/usm/camera/list"), _call("/vam/stream/job/allocations/list")]
    result = _run(monkeypatch, _params(items), handler)

    assert result.outcome.value == "succeeded"
    assert state["order"] == ["/usm/camera/list", "/vam/stream/job/allocations/list"]
    assert state["max_in_flight"] == 1


def test_fail_fast_stops_remaining(monkeypatch) -> None:
    """P13-004: 第 2 条 500 → 第 3 条无请求，整体 failed，items[1].ok=false。"""
    gateway = _Gateway(statuses={"/am/algorithm/config": 500})
    items = [
        _call("/usm/camera/list"),
        _call("/am/algorithm/config", "PUT"),
        _call("/usm/camera/list"),
    ]
    result = _run(monkeypatch, _params(items), gateway.handler)

    assert result.outcome.value == "failed"
    assert [path for _, path in gateway.seen] == ["/usm/camera/list", "/am/algorithm/config"]
    assert result.data is not None
    assert result.data["succeeded"] is False
    assert [item["ok"] for item in result.data["items"]] == [True, False]
    assert result.error is not None
    assert result.error.details["items"] == result.data["items"]
    assert result.error.details["failed_index"] == 1


def test_all_ok(monkeypatch) -> None:
    """P13-005: 两条都成功 → succeeded，items 全 ok。"""
    gateway = _Gateway()
    items = [_call("/usm/camera/list"), _threshold()]
    result = _run(monkeypatch, _params(items), gateway.handler)

    assert result.outcome.value == "succeeded"
    assert result.data["succeeded"] is True
    assert [item["ok"] for item in result.data["items"]] == [True, True]


def test_batch_requires_confirm(monkeypatch) -> None:
    """P13-006: 缺 confirmed → 拒，零请求。"""
    gateway = _Gateway()
    params = _params([_call("/usm/camera/list")])
    params.pop("confirmed")
    result = _run(monkeypatch, params, gateway.handler)

    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert gateway.seen == []


def test_result_size_bounded(monkeypatch) -> None:
    """P13-007: 20 条 × 大响应体，结果序列化后 < 32 KB，且 message 截断到 200。"""
    gateway = _Gateway(body_pad=50_000)
    items = [_call(f"/usm/camera/list?page={index}") for index in range(20)]
    result = _run(monkeypatch, _params(items), gateway.handler)

    assert result.outcome.value == "succeeded"
    assert len(json.dumps(result.data, ensure_ascii=False).encode("utf-8")) < 32 * 1024
    assert len(crip_call._batch_entry(0, True, "OK", "x" * 5_000)["message"]) == 200
