"""P2-02 契约守卫：任务类 WS 消息模型不得加字段、不得加类型（`05` §二、`R2-P2` §3）。

纯代码、不启 app：本轮只填处理逻辑，协议面必须保持 R1 冻结时的形状。
另把 P6 自查里「unknown 是否被当成可重试」固定成断言。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import (
    ConnectResponseMessage,
    ControlMessage,
    ControlOp,
    ProgressMessage,
    ResultMessage,
    TaskMessage,
    TaskOutcome,
    WsMessageType,
)


def test_ws_message_types_are_frozen_at_14() -> None:
    """`05` §二 的 14 个取值一个不能多（含「edge 回自检帧」这类新帧）。"""
    assert len(WsMessageType) == 14


def test_task_message_fields() -> None:
    assert set(TaskMessage.model_fields) == {
        "type",
        "request_id",
        "task_id",
        "conn_id",
        "action",
        "params",
        "heartbeat_interval_ms",
        "deadline_ms",
        "stale_ttl_ms",
    }
    assert "timeout_ms" not in TaskMessage.model_fields, "`03` §1.4 不接受 timeout_ms"


def test_progress_message_fields() -> None:
    assert set(ProgressMessage.model_fields) == {
        "type",
        "request_id",
        "task_id",
        "phase",
        "elapsed_ms",
        "output",
    }


def test_control_message_fields() -> None:
    assert set(ControlMessage.model_fields) == {"type", "request_id", "task_id", "op"}
    assert {op.value for op in ControlOp} == {"cancel"}


def test_result_message_fields() -> None:
    assert set(ResultMessage.model_fields) == {
        "type",
        "request_id",
        "task_id",
        "outcome",
        "data",
        "error",
    }
    assert {outcome.value for outcome in TaskOutcome} == {
        "succeeded",
        "failed",
        "not_executed",
        "unknown",
        "busy",
        "cancelled",
    }


def test_connect_response_has_no_env_field() -> None:
    """§3 / §5 第 1 条：不得给 `connect_response` 加 `env`（尤其 env）。"""
    assert set(ConnectResponseMessage.model_fields) == {
        "type",
        "request_id",
        "conn_id",
        "ok",
        "error",
    }


def test_unknown_is_not_retryable_and_not_started_is() -> None:
    """P6 自查 a：`unknown` 永不自动重试；下发前失败才可重试。"""
    assert RETRYABLE[ErrorCode.E_TASK_UNKNOWN] is False
    assert RETRYABLE[ErrorCode.E_TASK_NOT_STARTED] is True


def test_error_object_rejects_wrong_retryable_for_unknown() -> None:
    """码表是唯一判据：把 `E_TASK_UNKNOWN` 写成可重试必须在构造期被拒。"""
    with pytest.raises(ValidationError):
        ErrorObject(
            code=ErrorCode.E_TASK_UNKNOWN,
            message="未知",
            retryable=True,
            source=ErrorSource.CENTER,
            request_id="req-1",
        )
