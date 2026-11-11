"""P1-01：统一错误对象、错误映射、request_id。

判据来源：
- `03` §1.2 表格：七个字段的必填性与语义；HTTP 状态码与错误类别的一一对应。
- `03` §1.5（§五）码表：`retryable` 由码表决定，调用方不得改写。
- `05` §六：`X-Request-ID` 请求可带、未带则服务端生成、响应必须回写。
- `05` §七.2：`request_id` 由 local-client 入口生成，center 不得改写，edge 只透传。
"""

from __future__ import annotations

import pytest

from coglink.common.errors import (
    CATEGORY,
    HTTP_STATUS,
    CogLinkError,
    ErrorCategory,
    error_body,
    from_http_body,
    http_status,
)
from coglink.common.request_id import (
    REQUEST_ID_HEADER,
    coerce_request_id,
    is_request_id,
)
from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource

RID = "req-01J0000000000000000000000A"

# `03` §1.2：十句话与十个状态码，一条不多一条不少。
CATEGORY_STATUS = {
    ErrorCategory.INVALID_PARAMS: 400,
    ErrorCategory.UNAUTHORIZED: 401,
    ErrorCategory.FORBIDDEN: 403,
    ErrorCategory.NOT_FOUND: 404,
    ErrorCategory.CONFLICT: 409,
    ErrorCategory.PAYLOAD_TOO_LARGE: 413,
    ErrorCategory.RATE_LIMITED: 429,
    ErrorCategory.UNAVAILABLE: 503,
    ErrorCategory.DEPENDENCY_TIMEOUT: 504,
    ErrorCategory.INTERNAL: 500,
}


# ---------------------------------------------------------------- 错误映射


def test_every_code_has_exactly_one_category() -> None:
    """46 个码每个都要落到 `03` §1.2 的十类之一，不允许漏。"""
    assert set(CATEGORY) == set(ErrorCode)


def test_category_table_has_no_extra_codes() -> None:
    """映射表里不能出现码表以外的键（防止旧码残留）。"""
    assert {code.value for code in CATEGORY} == {code.value for code in ErrorCode}


def test_ten_categories_map_to_the_ten_contract_statuses() -> None:
    """`03` §1.2 末段：10 个类别 ↔ 10 个状态码。"""
    assert HTTP_STATUS == CATEGORY_STATUS


@pytest.mark.parametrize(("category", "status"), sorted(CATEGORY_STATUS.items()))
def test_category_status_pairs(category: ErrorCategory, status: int) -> None:
    assert HTTP_STATUS[category] == status


@pytest.mark.parametrize(
    ("code", "status"),
    [
        (ErrorCode.E_INVALID_PARAMS, 400),
        (ErrorCode.E_INVALID_PATH, 400),
        (ErrorCode.E_TTL_EXCEED, 400),
        (ErrorCode.E_EXTRACT_UNSUPPORTED, 400),
        (ErrorCode.E_AUTH_UNAUTHORIZED, 401),
        (ErrorCode.E_DEVICE_RESET, 401),
        (ErrorCode.E_DEVICE_EVICTED, 401),
        (ErrorCode.E_EDGE_TOKEN, 401),
        (ErrorCode.E_AUTH_FORBIDDEN, 403),
        (ErrorCode.E_CAPABILITY, 403),
        (ErrorCode.E_SESSION_FOREIGN, 403),
        (ErrorCode.E_NOT_FOUND, 404),
        (ErrorCode.E_DEVICE_NOT_FOUND, 404),
        (ErrorCode.E_KB_VERSION_NOT_FOUND, 404),
        (ErrorCode.E_KB_PATH_MISSING, 404),
        (ErrorCode.E_CONFLICT, 409),
        (ErrorCode.E_IDEMPOTENCY_CONFLICT, 409),
        (ErrorCode.E_PROTOCOL_VERSION, 409),
        (ErrorCode.E_KEY_VERSION, 409),
        (ErrorCode.E_SESSION_EXPIRED, 409),
        (ErrorCode.E_TASK_CANCELLED, 409),
        (ErrorCode.E_KB_REVISION_CONFLICT, 409),
        (ErrorCode.E_KB_SUBMISSION_STATE, 409),
        (ErrorCode.E_KB_UNCOMMITTED, 409),
        (ErrorCode.E_EDGE_QUOTA, 409),
        (ErrorCode.E_PAYLOAD_TOO_LARGE, 413),
        (ErrorCode.E_RATE_LIMITED, 429),
        (ErrorCode.E_EDGE_ENROLL_RATE, 429),
        (ErrorCode.E_UNAVAILABLE, 503),
        (ErrorCode.E_DEVICE_OFFLINE, 503),
        (ErrorCode.E_BUSY, 503),
        (ErrorCode.E_KB_SYNC_UNAVAILABLE, 503),
        (ErrorCode.E_KB_SYNC_TIMEOUT, 504),
        (ErrorCode.E_TASK_NOT_STARTED, 504),
        (ErrorCode.E_INTERNAL, 500),
        (ErrorCode.E_TASK_UNKNOWN, 500),
        (ErrorCode.E_TASK_FAILED, 500),
    ],
)
def test_code_status_spot_checks(code: ErrorCode, status: int) -> None:
    assert http_status(code) == status


@pytest.mark.parametrize("code", list(ErrorCode), ids=lambda c: c.value)
def test_http_status_always_derives_from_category(code: ErrorCode) -> None:
    """状态码只有一个来源：类别表。任何码都不例外。"""
    assert http_status(code) == HTTP_STATUS[CATEGORY[code]]
    assert http_status(code) in set(CATEGORY_STATUS.values())


def test_http_status_is_not_the_business_code() -> None:
    """`03` §1.2：状态码不能替代业务 code——46 个码只压成 10 个状态码。"""
    by_status: dict[int, set[ErrorCode]] = {}
    for code in ErrorCode:
        by_status.setdefault(http_status(code), set()).add(code)
    assert len(by_status) == len(CATEGORY_STATUS)
    assert sum(len(codes) for codes in by_status.values()) == len(ErrorCode)
    # 至少有一档必须承载多个码，否则说明「状态码 = 业务码」被悄悄实现了。
    assert max(len(codes) for codes in by_status.values()) > 1


# ------------------------------------------------------- CogLinkError 与构造


def test_coglink_error_carries_code_and_message() -> None:
    error = CogLinkError(
        ErrorCode.E_TASK_UNKNOWN,
        "任务结果未知：回包丢失，命令可能已执行",
        hint="请人工确认现场后再决定是否重试",
        details={"task_id": "task-01J0000000000000000000000B"},
    )
    assert isinstance(error, Exception)
    assert error.code is ErrorCode.E_TASK_UNKNOWN
    assert str(error) == "任务结果未知：回包丢失，命令可能已执行"
    assert error.hint == "请人工确认现场后再决定是否重试"
    assert error.details == {"task_id": "task-01J0000000000000000000000B"}


def test_coglink_error_hint_and_details_default_to_none() -> None:
    error = CogLinkError(ErrorCode.E_BUSY, "执行车道队列满")
    assert error.hint is None
    assert error.details is None


@pytest.mark.parametrize(
    ("code", "retryable"),
    [(ErrorCode.E_TASK_UNKNOWN, False), (ErrorCode.E_BUSY, True), (ErrorCode.E_NOT_FOUND, False)],
)
def test_coglink_error_retryable_comes_from_table(code: ErrorCode, retryable: bool) -> None:
    """`03` §1.3：retryable 只能来自码表，抛错处无法自行声明。"""
    assert CogLinkError(code, "x").retryable is retryable


def test_to_object_fills_source_and_request_id() -> None:
    error = CogLinkError(ErrorCode.E_DEVICE_OFFLINE, "设备离线，任务未下发")
    obj = error.to_object(source=ErrorSource.CENTER, request_id=RID)
    assert obj.code is ErrorCode.E_DEVICE_OFFLINE
    assert obj.source is ErrorSource.CENTER
    assert obj.request_id == RID
    assert obj.retryable is True


def test_to_object_accepts_plain_string_source() -> None:
    """接入层拿到的是字符串（HTTP 头、WS 帧），不需要先转枚举。"""
    obj = CogLinkError(ErrorCode.E_INTERNAL, "x").to_object(source="edge-agent", request_id=RID)
    assert obj.source is ErrorSource.EDGE_AGENT


def test_to_object_rejects_unknown_source() -> None:
    with pytest.raises(ValueError):
        CogLinkError(ErrorCode.E_INTERNAL, "x").to_object(source="somewhere", request_id=RID)


def test_to_object_rejects_empty_request_id() -> None:
    """`03` §1.2：request_id 必填，空串等于没给。"""
    with pytest.raises(ValueError):
        CogLinkError(ErrorCode.E_INTERNAL, "x").to_object(source=ErrorSource.CENTER, request_id="")


def test_to_wire_shape_is_the_same_object_for_every_channel() -> None:
    """`03` §1.2 的示例逐字段对齐。"""
    error = CogLinkError(
        ErrorCode.E_TASK_UNKNOWN,
        "任务结果未知：回包丢失，命令可能已执行",
        hint="请人工确认现场后再决定是否重试",
        details={"task_id": "task-1730000000000"},
    )
    payload = error.to_object(source=ErrorSource.CENTER, request_id=RID).to_wire()
    assert payload == {
        "code": "E_TASK_UNKNOWN",
        "message": "任务结果未知：回包丢失，命令可能已执行",
        "retryable": False,
        "hint": "请人工确认现场后再决定是否重试",
        "source": "center",
        "request_id": RID,
        "details": {"task_id": "task-1730000000000"},
    }


def test_missing_hint_and_details_are_absent_from_wire() -> None:
    payload = CogLinkError(ErrorCode.E_BUSY, "执行车道队列满").to_object(
        source=ErrorSource.EDGE_AGENT, request_id=RID
    )
    assert "hint" not in payload.to_wire()
    assert "details" not in payload.to_wire()


# ------------------------------------------------------------- HTTP 包装


def test_http_body_wraps_error_under_error_key() -> None:
    """`03` §1.2 / `05` §六：HTTP body 为 `{"error": {...}}`。"""
    obj = CogLinkError(ErrorCode.E_RATE_LIMITED, "请求过多").to_object(
        source=ErrorSource.CENTER, request_id=RID
    )
    body = error_body(obj)
    assert set(body) == {"error"}
    assert body["error"] == obj.to_wire()


def test_http_body_is_json_serializable() -> None:
    import json

    obj = CogLinkError(
        ErrorCode.E_KB_UNCOMMITTED,
        "存在未提交增量",
        details={"added": 2, "modified": 0, "deleted": 1},
    ).to_object(source=ErrorSource.LOCAL_CLIENT, request_id=RID)
    assert json.loads(json.dumps(error_body(obj)))["error"]["code"] == "E_KB_UNCOMMITTED"


def test_from_http_body_round_trips() -> None:
    original = CogLinkError(
        ErrorCode.E_KB_VERSION_NOT_FOUND,
        "指定版本不存在",
        details={"version": "V1.9"},
    ).to_object(source=ErrorSource.CENTER, request_id=RID)
    parsed = from_http_body(error_body(original), request_id="ignored")
    assert parsed == original


def test_from_http_body_keeps_body_request_id() -> None:
    """`05` §七.2：center 不得改写 request_id，收到什么就信什么。"""
    body = {
        "error": {
            "code": "E_INTERNAL",
            "message": "x",
            "retryable": False,
            "source": "center",
            "request_id": RID,
        }
    }
    assert from_http_body(body, request_id="req-01J1111111111111111111111A").request_id == RID


def test_from_http_body_uses_caller_request_id_when_body_lacks_it() -> None:
    body = {"error": {"code": "E_INTERNAL", "message": "x"}}
    parsed = from_http_body(body, request_id=RID)
    assert parsed.request_id == RID
    assert parsed.source is ErrorSource.CENTER
    assert parsed.retryable is False


def test_from_http_body_normalizes_unknown_code_to_internal() -> None:
    """ERR-006 的口径：未知码归 `E_INTERNAL`，但保留原始码供排查。"""
    body = {"error": {"code": "E_LEGACY_THING", "message": "旧码", "request_id": RID}}
    parsed = from_http_body(body, request_id=RID)
    assert parsed.code is ErrorCode.E_INTERNAL
    assert parsed.details == {"reason": "code 不在码表内", "original_code": "E_LEGACY_THING"}


def test_from_http_body_truncates_absurd_original_code() -> None:
    """原始码来自对端，回显前截断，不让它把日志撑爆。"""
    body = {"error": {"code": "E_" + "X" * 500}}
    details = from_http_body(body, request_id=RID).details
    assert details is not None
    assert len(str(details["original_code"])) == 64


def test_from_http_body_overrides_wrong_retryable() -> None:
    """对端写错 retryable 时以本地码表为准，不信任传输值。"""
    body = {"error": {"code": "E_TASK_UNKNOWN", "retryable": True, "request_id": RID}}
    parsed = from_http_body(body, request_id=RID)
    assert parsed.retryable is False


def test_from_http_body_rejects_non_mapping_body() -> None:
    parsed = from_http_body(["not", "an", "object"], request_id=RID)
    assert parsed.code is ErrorCode.E_INTERNAL
    assert parsed.request_id == RID
    assert parsed.details == {"reason": "响应体不是 JSON 对象"}


def test_from_http_body_rejects_missing_error_key() -> None:
    parsed = from_http_body({"detail": "nope"}, request_id=RID)
    assert parsed.code is ErrorCode.E_INTERNAL
    assert parsed.details == {"reason": "响应体缺少 error 对象"}


def test_from_http_body_rejects_non_mapping_error() -> None:
    parsed = from_http_body({"error": "boom"}, request_id=RID)
    assert parsed.code is ErrorCode.E_INTERNAL
    assert parsed.details == {"reason": "error 字段不是对象"}


def test_from_http_body_drops_non_mapping_details() -> None:
    body = {"error": {"code": "E_CONFLICT", "details": ["a"], "request_id": RID}}
    assert from_http_body(body, request_id=RID).details is None


def test_from_http_body_falls_back_on_invalid_source() -> None:
    body = {"error": {"code": "E_CONFLICT", "source": "nowhere", "request_id": RID}}
    assert from_http_body(body, request_id=RID).source is ErrorSource.CENTER


def test_from_http_body_coerces_non_string_message() -> None:
    body = {"error": {"code": "E_CONFLICT", "message": 42, "request_id": RID}}
    assert isinstance(from_http_body(body, request_id=RID).message, str)


def test_error_object_is_frozen() -> None:
    obj = CogLinkError(ErrorCode.E_INTERNAL, "x").to_object(
        source=ErrorSource.CENTER, request_id=RID
    )
    assert isinstance(obj, ErrorObject)
    with pytest.raises(ValueError):
        obj.code = ErrorCode.E_BUSY  # type: ignore[misc]


# --------------------------------------------------------------- request_id

ULID_CHARS = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def test_request_id_header_name() -> None:
    """`05` §六：响应必须回写 `X-Request-ID`。"""
    assert REQUEST_ID_HEADER == "X-Request-ID"


def test_request_id_format() -> None:
    value = coerce_request_id(None)
    assert value.startswith("req-")
    suffix = value[len("req-") :]
    assert len(suffix) == 26
    assert set(suffix) <= ULID_CHARS


def test_request_id_is_unique() -> None:
    assert len({coerce_request_id(None) for _ in range(200)}) == 200


def test_request_id_sorts_by_time() -> None:
    """ULID 前缀按时间单调，日志按 request_id 排序即可还原调用顺序。"""
    first = coerce_request_id(None)
    second = coerce_request_id(None)
    assert first[:8] <= second[:8]


@pytest.mark.parametrize(
    "raw",
    [
        "req-01J0000000000000000000000A",
        "req-7ZZZZZZZZZZZZZZZZZZZZZZZZZ",
        "req-00000000000000000000000000",
    ],
)
def test_coerce_passes_through_valid_ids(raw: str) -> None:
    """`05` §七.2：合法 request_id 原样透传，一个字都不改。"""
    assert coerce_request_id(raw) == raw
    assert is_request_id(raw) is True


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "req-",
        "req-01J0000000000000000000000",  # 25 位
        "req-01J0000000000000000000000AA",  # 27 位
        "REQ-01J0000000000000000000000A",  # 前缀大写
        "req-01j0000000000000000000000a",  # 小写
        "req-01J0000000000000000000000U",  # U 不在 Crockford 字母表
        "req-01J0000000000000000000000I",  # I 不在 Crockford 字母表
        "req-01J0000000000000000000000-",
        "01J0000000000000000000000A00",  # 少前缀
        "req-01J0000000000000000000000A\n",
        "req-" + "0" * 26 + "x",
    ],
)
def test_coerce_replaces_malformed_ids(raw: str) -> None:
    """格式不合法时视为未带（`05` §六），生成新的，且不回显原值。"""
    value = coerce_request_id(raw)
    assert value != raw
    assert is_request_id(value) is True


@pytest.mark.parametrize(
    "raw", ["", "req-", "req-01J0000000000000000000000U", "REQ-01J0000000000000000000000A"]
)
def test_is_request_id_rejects(raw: str) -> None:
    assert is_request_id(raw) is False


@pytest.mark.parametrize("raw", [None, "01J0000000000000000000000A"])
def test_is_request_id_handles_non_ids(raw: str | None) -> None:
    assert is_request_id(raw) is False


def test_coerce_never_returns_empty() -> None:
    for raw in (None, "", "  ", "garbage"):
        assert coerce_request_id(raw).startswith("req-")


def test_retryable_table_is_the_only_source() -> None:
    """收尾对照：`to_object` 出来的 retryable 必须与 `03` §五 码表逐码一致。"""
    for code in ErrorCode:
        obj = CogLinkError(code, "x").to_object(source=ErrorSource.CENTER, request_id=RID)
        assert obj.retryable is RETRYABLE[code]


@pytest.mark.parametrize("raw_code", [None, 42, ["E_INTERNAL"], {"v": 1}])
def test_from_http_body_rejects_non_string_code(raw_code: object) -> None:
    """码不是字符串时同样归 `E_INTERNAL`，并把原值留在 details 里。"""
    parsed = from_http_body({"error": {"code": raw_code}}, request_id=RID)
    assert parsed.code is ErrorCode.E_INTERNAL
    assert parsed.details is not None
    assert parsed.details["reason"] == "code 缺失或不是字符串"


def test_from_http_body_missing_code_key() -> None:
    parsed = from_http_body({"error": {"message": "只有文案"}}, request_id=RID)
    assert parsed.code is ErrorCode.E_INTERNAL
    assert parsed.details is not None
    assert parsed.details["original_code"] == "None"
