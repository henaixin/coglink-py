"""P11-046~051: `op=threshold` 读改写阈值（§1.6）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from coglink.actions import crip_call
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ProgressMessage, TaskMessage

_CONFIGS = "/vam/stream/job/combination/caisa_v4/configs"

_THRESHOLD: dict[str, Any] = {
    "type": "param",
    "name": "params",
    "vals": [
        {"type": "float", "name": "det_th", "vals": [0.4]},
        {"type": "float", "name": "mode_th", "vals": [0.3]},
        {"type": "float", "name": "iou_th", "vals": [0.45]},
    ],
}


def _params(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "threshold",
        "base_url": "https://camera.example.com",
        "username": "operator",
        "password": "s3cret",
        "job_id": "job-1",
        "algorithm_id": 7,
        "patches": [{"name": "det_th", "vals": [0.5]}],
        "target": "client",
        "confirmed": True,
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


class _Platform:
    """In-memory combination config store."""

    def __init__(self, *, algorithm_id: int = 7, stale: bool = False) -> None:
        self.algorithm_id = algorithm_id
        self.stale = stale
        self.seen: list[httpx.Request] = []
        self.posts: list[dict[str, Any]] = []
        self.threshold = json.loads(json.dumps(_THRESHOLD))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.path != _CONFIGS:
            return httpx.Response(404, json={"errorCode": 40401})
        if request.method == "GET":
            row = {
                "algorithm_id": self.algorithm_id,
                "threshold_v4": json.dumps(self.threshold, ensure_ascii=False),
            }
            return httpx.Response(200, json={"data": [row]})
        body = json.loads(request.content)
        self.posts.append(body)
        if not self.stale:
            self.threshold = json.loads(body["threshold_v4"])
        return httpx.Response(200, json={"errorCode": 0})


def _config_requests(platform: _Platform) -> list[str]:
    return [r.method for r in platform.seen if r.url.path == _CONFIGS]


def _param(doc: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in doc["vals"] if item["name"] == name)


def test_read_modify_write_order(monkeypatch) -> None:
    """P11-046: GET → POST → GET, and the write targets the right algorithm/field."""
    platform = _Platform()
    result = _run(monkeypatch, _params(), platform.handler)

    assert result.outcome.value == "succeeded"
    assert _config_requests(platform) == ["GET", "POST", "GET"]
    post = platform.posts[0]
    assert post["fields"] == ["threshold_v4"]
    assert post["algorithm_ids"] == [7]
    assert post["job_id"] == "job-1"
    assert result.data["risk_level"] == "R1"
    assert result.data["before_source"] == "api"
    assert result.data["verified"] is True


def test_patches_preserve_other_params(monkeypatch) -> None:
    """P11-047: only the named parameter changes; type/name/other params stay put."""
    platform = _Platform()
    _run(monkeypatch, _params(), platform.handler)

    written = json.loads(platform.posts[0]["threshold_v4"])
    assert _param(written, "det_th")["vals"] == [0.5]
    assert _param(written, "mode_th")["vals"] == [0.3]
    assert _param(written, "iou_th")["vals"] == [0.45]
    assert written["type"] == "param"
    assert written["name"] == "params"


def test_unknown_param_rejected(monkeypatch) -> None:
    """P11-048: unknown patch name → E_INVALID_PARAMS and no write request."""
    platform = _Platform()
    params = _params(patches=[{"name": "no_such_th", "vals": [0.5]}])
    result = _run(monkeypatch, params, platform.handler)

    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert platform.posts == []
    assert _config_requests(platform) == ["GET"]


def test_threshold_v4_is_json_string(monkeypatch) -> None:
    """P11-049: the write body carries threshold_v4 as a JSON-encoded str."""
    platform = _Platform()
    _run(monkeypatch, _params(), platform.handler)

    encoded = platform.posts[0]["threshold_v4"]
    assert isinstance(encoded, str)
    assert json.loads(encoded)["vals"][0]["name"] == "det_th"


def test_verify_false_when_readback_stale(monkeypatch) -> None:
    """P11-050: the read-back still shows the old value → verified=false, no rollback."""
    platform = _Platform(stale=True)
    result = _run(monkeypatch, _params(), platform.handler)

    assert result.outcome.value == "succeeded"
    assert result.data["verified"] is False
    assert result.data["before"]["det_th"] == [0.4]
    assert result.data["after"]["det_th"] == [0.4]
    assert len(platform.posts) == 1


def test_missing_algorithm_rejected(monkeypatch) -> None:
    """P11-051: the algorithm is absent from the job's combinations."""
    platform = _Platform(algorithm_id=99)
    result = _run(monkeypatch, _params(), platform.handler)

    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert platform.posts == []
