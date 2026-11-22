"""R15 C-09: `op="flow"` 多步确认执行（plan → token → 顺序执行）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from coglink.actions import confirmation, crip_call
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

BASE_URL = "https://crip.test"
_Handler = Callable[[str, str, object], httpx.Response]

_WRITE_STEPS: list[dict[str, object]] = [
    {"method": "POST", "path": "/vam/stream/job/run", "body": {"job_id": "j1"}},
    {"method": "DELETE", "path": "/vam/stream/job/j1"},
]
_PLACEHOLDER_STEPS: list[dict[str, object]] = [
    {"method": "GET", "path": "/vam/stream/jobs"},
    {
        "method": "POST",
        "path": "/vam/stream/job/run",
        "body": {"job_id": "${step1.data.job_id}"},
    },
]


class _Sink:
    def __init__(self) -> None:
        self.stages: list[str] = []

    async def report(self, stage: str, detail: object = None) -> None:
        self.stages.append(stage)


@pytest.fixture(autouse=True)
def _reset_confirmation() -> None:
    confirmation.reset_for_tests()


def _task(params: dict[str, object]) -> TaskMessage:
    return TaskMessage.model_construct(
        request_id="req-flow", task_id="task-flow", params=params
    )


def _params(steps: list[dict[str, object]], **extra: object) -> dict[str, object]:
    params: dict[str, object] = {
        "op": "flow",
        "base_url": BASE_URL,
        "username": "admin",
        "password": "pw",
        "steps": steps,
    }
    params.update(extra)
    return params


def _run(
    params: dict[str, object],
    handler: _Handler,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ResultMessage, list[dict[str, object]]]:
    """登录用桩替换（不碰 SM2），业务请求走 MockTransport 并记录实际下发内容。"""
    seen: list[dict[str, object]] = []

    def _transport(request: httpx.Request) -> httpx.Response:
        raw = request.content.decode("utf-8") if request.content else ""
        body: object = json.loads(raw) if raw else None
        seen.append({"method": request.method, "path": request.url.path, "json": body})
        return handler(request.method, request.url.path, body)

    def _client(*args: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(_transport))

    async def _login(*args: object) -> httpx.Response:
        return httpx.Response(200, json={"user_token": "tk-flow"})

    monkeypatch.setattr(crip_call, "build_client", _client)
    monkeypatch.setattr(crip_call, "_login_exchange", _login)
    result = asyncio.run(crip_call.crip_call_action(_task(params), _Sink()))
    return result, seen


def _plan_token(steps: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch) -> str:
    result, seen = _run(_params(steps), lambda m, p, b: httpx.Response(500), monkeypatch)
    assert result.outcome is TaskOutcome.SUCCEEDED
    token = (result.data or {})["confirm_token"]
    assert isinstance(token, str) and token
    assert seen == [], "plan 阶段不得发业务请求"
    return token


def _ok(method: str, path: str, body: object) -> httpx.Response:
    return httpx.Response(200, json={"data": {}})


def test_flow_without_token_returns_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    result, seen = _run(_params(_WRITE_STEPS), _ok, monkeypatch)
    assert result.outcome is TaskOutcome.SUCCEEDED
    data = result.data or {}
    assert data["confirmation_required"] is True
    assert data["risk_level"] == "R2"
    assert isinstance(data["confirm_token"], str)
    plan: Any = data["plan"]
    assert plan["step_count"] == len(_WRITE_STEPS)
    steps: Any = plan["steps"]
    for index, step in enumerate(steps):
        assert step["index"] == index
        assert step["impact"], "每一步都要给出影响面"
    assert seen == []


def test_flow_with_token_executes_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _plan_token(_WRITE_STEPS, monkeypatch)
    params = _params(_WRITE_STEPS, confirmed=True, confirm_token=token)
    result, seen = _run(params, _ok, monkeypatch)
    assert result.outcome is TaskOutcome.SUCCEEDED
    data = result.data or {}
    completed: Any = data["completed_steps"]
    assert [step["index"] for step in completed] == [0, 1]
    assert [step["status_code"] for step in completed] == [200, 200]
    assert [item["path"] for item in seen] == [
        "/vam/stream/job/run",
        "/vam/stream/job/j1",
    ]
    assert data["risk_level"] == "R2"


def test_flow_stops_at_failed_step(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _plan_token(_WRITE_STEPS, monkeypatch)

    def _handler(method: str, path: str, body: object) -> httpx.Response:
        if path.endswith("/run"):
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(500, json={})

    params = _params(_WRITE_STEPS, confirmed=True, confirm_token=token)
    result, seen = _run(params, _handler, monkeypatch)
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    details = result.error.details or {}
    failed: Any = details["failed_step"]
    assert failed["index"] == 1
    completed: Any = details["completed_steps"]
    assert len(completed) == 1
    assert details["rollback_hint"]
    executed: Any = details["executed_steps"]
    assert len(executed) == 2, "失败步骤也要留审计记录"
    assert [item["path"] for item in seen] == [
        "/vam/stream/job/run",
        "/vam/stream/job/j1",
    ]


def test_flow_resolves_placeholder_from_previous_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = _plan_token(_PLACEHOLDER_STEPS, monkeypatch)

    def _handler(method: str, path: str, body: object) -> httpx.Response:
        if method == "GET":
            return httpx.Response(200, json={"data": {"job_id": "J-42", "items": []}})
        return httpx.Response(200, json={"data": {}})

    params = _params(_PLACEHOLDER_STEPS, confirmed=True, confirm_token=token)
    result, seen = _run(params, _handler, monkeypatch)
    assert result.outcome is TaskOutcome.SUCCEEDED
    assert seen[1]["json"] == {"job_id": "J-42"}
    executed: Any = (result.data or {})["executed_steps"]
    assert executed[1]["body"] == {"job_id": "J-42"}


def test_flow_rejects_more_than_eight_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = [{"method": "GET", "path": f"/vam/step/{index}"} for index in range(9)]
    result, seen = _run(_params(steps), _ok, monkeypatch)
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "8" in result.error.message
    assert seen == []


def test_flow_token_binds_whole_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _plan_token(_WRITE_STEPS, monkeypatch)
    tampered = [
        dict(_WRITE_STEPS[0]),
        {**_WRITE_STEPS[1], "path": "/vam/stream/job/j2"},
    ]
    params = _params(tampered, confirmed=True, confirm_token=token)
    result, seen = _run(params, _ok, monkeypatch)
    assert result.outcome is TaskOutcome.FAILED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_INVALID_PARAMS
    assert "确认" in result.error.message
    assert seen == []
