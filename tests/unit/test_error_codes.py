"""P0-02 契约：错误码枚举必须与 `03` §五 逐字一致（46 条）。

清单从 `03-工具契约.md` §5.1~§5.4 原文抄录，不引任何其它来源。
"""

from __future__ import annotations

import pytest

from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource

# `03` §5.1 通用、认证与协议（17）
GENERAL_CODES = {
    "E_INVALID_PARAMS",
    "E_INVALID_PATH",
    "E_PAYLOAD_TOO_LARGE",
    "E_NOT_FOUND",
    "E_AUTH_UNAUTHORIZED",
    "E_AUTH_FORBIDDEN",
    "E_DEVICE_RESET",
    "E_DEVICE_EVICTED",
    "E_CONFLICT",
    "E_IDEMPOTENCY_CONFLICT",
    "E_RATE_LIMITED",
    "E_PROTOCOL_VERSION",
    "E_CAPABILITY",
    "E_KEY_VERSION",
    "E_TTL_EXCEED",
    "E_UNAVAILABLE",
    "E_INTERNAL",
}

# `03` §5.2 设备、会话与任务（11）
DEVICE_TASK_CODES = {
    "E_DEVICE_NOT_FOUND",
    "E_DEVICE_OFFLINE",
    "E_SESSION_EXPIRED",
    "E_SESSION_PEER_GONE",
    "E_SESSION_SERVER_GONE",
    "E_SESSION_FOREIGN",
    "E_TASK_NOT_STARTED",
    "E_TASK_UNKNOWN",
    "E_TASK_FAILED",
    "E_TASK_CANCELLED",
    "E_BUSY",
}

# `03` §5.3 知识库、同步与管理（13）
KB_CODES = {
    "E_KB_VERSION_NOT_FOUND",
    "E_KB_VERSION_INCOMPATIBLE",
    "E_KB_BASE_VERSION_CONFLICT",
    "E_KB_SYNC_UNAVAILABLE",
    "E_KB_SYNC_TIMEOUT",
    "E_KB_HASH_MISMATCH",
    "E_KB_INDEX_CORRUPT",
    "E_KB_REVISION_CONFLICT",
    "E_KB_SUBMISSION_STATE",
    "E_KB_PATH_MISSING",
    "E_KB_UNCOMMITTED",
    "E_EXTRACT_UNSUPPORTED",
    "E_EXTRACT_FAILED",
}

# `03` §5.4 设备登记（5）
ENROLL_CODES = {
    "E_EDGE_TOKEN",
    "E_EDGE_ENROLL_RATE",
    "E_EDGE_ENROLL_CONFLICT",
    "E_EDGE_NET",
    "E_EDGE_QUOTA",
}

ALL_CODES = GENERAL_CODES | DEVICE_TASK_CODES | KB_CODES | ENROLL_CODES

# `03` 码表中 retryable=true 的码；`E_SESSION_*` 带 `*` 脚注：
# 任务已下发后不得返回这些码，但码本身的 retryable 仍为 true。
RETRYABLE_CODES = {
    "E_RATE_LIMITED",
    "E_UNAVAILABLE",
    "E_DEVICE_NOT_FOUND",
    "E_DEVICE_OFFLINE",
    "E_SESSION_EXPIRED",
    "E_SESSION_PEER_GONE",
    "E_SESSION_SERVER_GONE",
    "E_TASK_NOT_STARTED",
    "E_BUSY",
    "E_KB_SYNC_UNAVAILABLE",
    "E_KB_SYNC_TIMEOUT",
    "E_KB_HASH_MISMATCH",
    "E_KB_INDEX_CORRUPT",
    "E_KB_UNCOMMITTED",
    "E_EDGE_ENROLL_RATE",
    "E_EDGE_NET",
}


def test_total_is_46() -> None:
    """四个小节合计 46 条，不多不少。"""
    assert len(ALL_CODES) == 46


def test_enum_matches_contract_exactly() -> None:
    """枚举成员与 `03` §五 逐字相等（多一个或少一个都算契约漂移）。"""
    assert {code.value for code in ErrorCode} == ALL_CODES


def test_enum_members_are_plain_strings() -> None:
    """code 是稳定机器码：全大写、`E_` 前缀、无空白。"""
    for code in ErrorCode:
        assert code.value.startswith("E_")
        assert code.value == code.value.upper()
        assert code.value.strip() == code.value


def test_retryable_table_covers_all_codes() -> None:
    """码表的 retryable 列必须有值，不允许缺省。"""
    assert set(RETRYABLE) == {code.value for code in ErrorCode}


@pytest.mark.parametrize("code", sorted(RETRYABLE_CODES))
def test_retryable_true_codes(code: str) -> None:
    assert RETRYABLE[ErrorCode(code)] is True


@pytest.mark.parametrize("code", sorted(ALL_CODES - RETRYABLE_CODES))
def test_retryable_false_codes(code: str) -> None:
    assert RETRYABLE[ErrorCode(code)] is False


def test_task_unknown_is_never_retryable() -> None:
    """`03` §1.3：unknown 禁止系统自动重试，这是不可妥协的一条。"""
    assert RETRYABLE[ErrorCode.E_TASK_UNKNOWN] is False


def test_error_source_values() -> None:
    """`03` §1.2：source 只有三个取值。"""
    assert {source.value for source in ErrorSource} == {"local-client", "center", "edge-agent"}


def test_error_object_serializes_all_required_fields() -> None:
    """MCP/WS/HTTP 共用的同一个逻辑错误对象。"""
    error = ErrorObject(
        code=ErrorCode.E_TASK_UNKNOWN,
        message="任务结果未知：回包丢失，命令可能已执行",
        retryable=False,
        source=ErrorSource.CENTER,
        request_id="req-01J0000000000000000000000A",
        hint="请人工确认现场后再决定是否重试",
        details={"task_id": "task-01J0000000000000000000000B"},
    )
    payload = error.to_wire()
    assert payload == {
        "code": "E_TASK_UNKNOWN",
        "message": "任务结果未知：回包丢失，命令可能已执行",
        "retryable": False,
        "source": "center",
        "request_id": "req-01J0000000000000000000000A",
        "hint": "请人工确认现场后再决定是否重试",
        "details": {"task_id": "task-01J0000000000000000000000B"},
    }


def test_error_object_optional_fields_omitted() -> None:
    """hint 与 details 是可选字段，缺省时不出现在序列化结果里。"""
    error = ErrorObject(
        code=ErrorCode.E_INTERNAL,
        message="未分类内部错误",
        retryable=False,
        source=ErrorSource.CENTER,
        request_id="req-01J0000000000000000000000C",
    )
    payload = error.to_wire()
    assert "hint" not in payload
    assert "details" not in payload


def test_error_object_rejects_retryable_mismatch() -> None:
    """retryable 由码表决定，构造时给错值必须报错而不是静默接受。"""
    with pytest.raises(ValueError):
        ErrorObject(
            code=ErrorCode.E_TASK_UNKNOWN,
            message="x",
            retryable=True,
            source=ErrorSource.CENTER,
            request_id="req-01J0000000000000000000000D",
        )


def test_error_object_rejects_unknown_code() -> None:
    """`03` §五：不得定义同义码或私有码。"""
    with pytest.raises(ValueError):
        ErrorObject(
            code="E_NOT_A_CODE",  # type: ignore[arg-type]
            message="x",
            retryable=False,
            source=ErrorSource.CENTER,
            request_id="req-01J0000000000000000000000E",
        )
