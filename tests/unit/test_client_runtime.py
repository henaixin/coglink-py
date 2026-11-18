"""ClientRuntime._call_over_ws 的失败分支回归（MCP-003）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from coglink.client.runtime import ClientRuntime
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import TaskOutcome


class _WS:
    closed = False

    async def send_task(self, message: object) -> None:
        return None


class _Waiter:
    def __init__(self, outcome: SimpleNamespace) -> None:
        self.outcome = outcome

    async def prepare(self, **kwargs: object) -> None:
        return None

    def forget(self, task_id: str) -> None:
        return None

    async def wait(self, task_id: str, **kwargs: object) -> SimpleNamespace:
        return self.outcome

    def release(self, task_id: str) -> None:
        return None


def _error() -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message="批量失败",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id="req-1",
    )


def _runtime(outcome: SimpleNamespace) -> ClientRuntime:
    runtime = object.__new__(ClientRuntime)
    runtime.ws = _WS()  # type: ignore[assignment]
    runtime.waiter = _Waiter(outcome)  # type: ignore[assignment]
    return runtime


def _call(runtime: ClientRuntime) -> dict[str, object]:
    return asyncio.run(runtime._call_over_ws("conn-1", "crip_call", {"op": "batch"}, {}))


def test_failure_outcome_payload_has_only_error() -> None:
    runtime = _runtime(SimpleNamespace(error=_error(), result=None))
    payload = _call(runtime)
    assert set(payload) == {"error"}
    assert "data" not in payload


def test_failure_result_payload_has_only_error() -> None:
    failed = SimpleNamespace(
        task_id="task-1",
        outcome=TaskOutcome.FAILED,
        data={"items": [{"index": 0}]},
        error=_error(),
    )
    runtime = _runtime(SimpleNamespace(error=None, result=failed))
    payload = _call(runtime)
    assert set(payload) == {"error"}
    assert "data" not in payload
