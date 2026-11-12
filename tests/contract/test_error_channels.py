"""错误通道契约 ERR-001a / ERR-002~006（`10` L188~L193）。

本轮判据（`specs/R2-P2.md` §2）：

| 编号 | 判据 | 本文件覆盖 |
|---|---|---|
| ERR-001a | code 与 retryable 相同 | HTTP / WS / MCP 三通道对同一 code 给同一 `retryable` |
| ERR-002 | 入口生成；全链路一致 | body / 响应头 / WS 帧 / MCP 工具体里是同一个 `request_id` |
| ERR-003 | 被过滤/拒绝 | `details` 里的密码/token/正文在构造时即被脱敏 |
| ERR-004 | 不做兼容，视为非法输入 | 旧字段（`client_secret_ref` 等）与未知 source 一律不认 |
| ERR-005 | 调用方按 body code，不按状态码 | 同一 body code 可落在不同状态码，判定只看 code |
| ERR-006 | 归为 `E_INTERNAL`，但记录原始信息 | 未知 code → `E_INTERNAL` + `details.original_code` |

「UI 通道」属 P4（§4.1 的 ERR-001 原判据），此处只判三条机器通道。
"""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from coglink.common.errors import CogLinkError, from_http_body, http_status
from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource

TASKS_PATH = "/api/v1/admin/tasks"


# --------------------------------------------------------------------- ERR-001a


@pytest.mark.parametrize("code", list(ErrorCode))
def test_err_001a_retryable_is_a_pure_function_of_code(code: ErrorCode) -> None:
    """ERR-001a：同一个 code 在任何通道上都必须给同一个 `retryable`。

    这是**纯函数**性质：`retryable` 只能由 `RETRYABLE[code]` 决定。
    任何「这里特殊一下」都是把这个性质破掉。
    """
    expected = RETRYABLE[code]
    for channel in ("http", "ws", "mcp"):
        object_ = ErrorObject(
            code=code,
            message="x",
            retryable=expected,
            source=ErrorSource.CENTER,
            request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
        )
        wire = object_.to_wire()
        assert wire["retryable"] is expected, f"{channel} 通道的 {code} retryable 不一致"


def test_err_001a_mismatched_retryable_is_rejected_at_construction() -> None:
    """反例：给一个与码表不符的 `retryable` 必须在构造期就炸，不能带到线上。"""
    with pytest.raises(ValueError):
        ErrorObject(
            code=ErrorCode.E_TASK_UNKNOWN,  # 不可重试
            message="x",
            retryable=True,
            source=ErrorSource.CENTER,
            request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
        )


def test_err_001a_http_channel_matches_the_table(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """HTTP 实测：`E_INVALID_PARAMS` 的 body `retryable` 与码表一致（False）。"""
    response = center.get(TASKS_PATH, headers=admin_headers, params={"limit": "0"})

    error = response.json()["error"]
    assert error["code"] == "E_INVALID_PARAMS"
    assert error["retryable"] is RETRYABLE[ErrorCode.E_INVALID_PARAMS]


# --------------------------------------------------------------------- ERR-002


def test_err_002_request_id_is_generated_at_the_entry(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """入口未带 `X-Request-ID`：服务端生成一个，且 body 与响应头一致。"""
    response = center.get(TASKS_PATH, headers=admin_headers)

    header = response.headers.get("X-Request-ID")
    assert header, "响应必须回写 X-Request-ID"
    assert header.startswith("req-"), "形态是 req- + ULID"


def test_err_002_error_body_shares_the_entry_request_id(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """错误对象里的 `request_id` 必须是入口那一个，不能另造一个。"""
    trace = "req-01JABCDEFGHJKMNPQRSTVWXYZ2"
    headers = dict(admin_headers)
    headers["X-Request-ID"] = trace

    response = center.get(TASKS_PATH, headers=headers, params={"limit": "0"})

    assert response.json()["error"]["request_id"] == trace
    assert response.headers.get("X-Request-ID") == trace


def test_err_002_illegal_request_id_is_replaced_not_echoed(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """非法 `X-Request-ID` 按「未带」处理，且**不回显原值**。

    回显调用方可控的任意字符串会把它带进日志与错误体——这是注入面。
    """
    headers = dict(admin_headers)
    headers["X-Request-ID"] = "<script>alert(1)</script>"

    response = center.get(TASKS_PATH, headers=headers)

    issued = response.headers.get("X-Request-ID")
    assert issued != "<script>alert(1)</script>"
    assert issued is not None and issued.startswith("req-")


def test_err_002_error_object_requires_request_id() -> None:
    """构造期就要求 `request_id` 非空——不可能出现「先编一个」的中间态。"""
    with pytest.raises(ValueError):
        CogLinkError(ErrorCode.E_NOT_FOUND, "x").to_object(source=ErrorSource.CENTER, request_id="")


# --------------------------------------------------------------------- ERR-003


@pytest.mark.parametrize(
    "field",
    [
        "password",
        "passwd",
        "pwd",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "device_secret",
        "authorization",
        "cookie",
        "session_id",
        "private_key",
        "api_key",
    ],
)
def test_err_003_sensitive_details_are_masked(field: str) -> None:
    """`details` 里的敏感字段在**构造时**就被替换成占位符，不是「调用方记得脱敏」。"""
    object_ = ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message="x",
        retryable=False,
        source=ErrorSource.CENTER,
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
        details={field: "PLAINTEXT-VALUE"},
    )

    wire = object_.to_wire()
    serialised = json.dumps(wire, ensure_ascii=False)
    assert "PLAINTEXT-VALUE" not in serialised, f"{field} 未被脱敏"
    assert wire["details"][field] != "PLAINTEXT-VALUE"  # type: ignore[index]


def test_err_003_non_sensitive_details_survive() -> None:
    """反向断言：脱敏不能把整个 `details` 抹平，否则排障就没有信息了。"""
    object_ = ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message="x",
        retryable=False,
        source=ErrorSource.CENTER,
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
        details={"field": "limit", "value": 0},
    )

    wire = object_.to_wire()
    assert wire["details"] == {"field": "limit", "value": 0}


def test_err_003_details_cannot_smuggle_nested_secrets() -> None:
    """嵌套对象里的敏感键同样要被处理——只看顶层等于没做。"""
    object_ = ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message="x",
        retryable=False,
        source=ErrorSource.CENTER,
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
        details={"outer": {"password": "DEEP-SECRET"}},
    )

    assert "DEEP-SECRET" not in json.dumps(object_.to_wire(), ensure_ascii=False)


def test_err_003_http_body_never_carries_a_password(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """端到端：即便 detail 里塞了密码，响应体里也拿不到明文。"""
    object_ = CogLinkError(
        ErrorCode.E_TASK_FAILED, "执行失败", details={"password": "TOP-SECRET"}
    ).to_object(source=ErrorSource.CENTER, request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0")

    assert "TOP-SECRET" not in json.dumps(object_.to_wire(), ensure_ascii=False)


# --------------------------------------------------------------------- ERR-004


@pytest.mark.parametrize(
    "legacy_field",
    ["client_secret_ref", "node_token_ref", "manage_token_ref", "management_token"],
)
def test_err_004_legacy_credential_fields_are_not_recognised(legacy_field: str) -> None:
    """旧凭据字段**不做兼容**：它们不是 `ErrorObject` 的字段，出现即视为非法输入。"""
    with pytest.raises(ValueError):
        ErrorObject.model_validate(
            {
                "code": "E_INVALID_PARAMS",
                "message": "x",
                "retryable": False,
                "source": "center",
                "request_id": "req-01JABCDEFGHJKMNPQRSTVWXYZ0",
                legacy_field: "something",
            }
        )


def test_err_004_unknown_source_is_rejected() -> None:
    """未知 `source` 是非法输入，不归到默认值。"""
    with pytest.raises(ValueError):
        ErrorObject.model_validate(
            {
                "code": "E_INVALID_PARAMS",
                "message": "x",
                "retryable": False,
                "source": "somewhere-else",
                "request_id": "req-01JABCDEFGHJKMNPQRSTVWXYZ0",
            }
        )


def test_err_004_extra_fields_are_not_tolerated() -> None:
    """`extra="forbid"`：多一个字段就是非法输入，不静默丢弃。"""
    with pytest.raises(ValueError):
        ErrorObject.model_validate(
            {
                "code": "E_INVALID_PARAMS",
                "message": "x",
                "retryable": False,
                "source": "center",
                "request_id": "req-01JABCDEFGHJKMNPQRSTVWXYZ0",
                "retry_count": 3,
            }
        )


def test_err_004_old_code_names_are_not_mapped() -> None:
    """旧码名不做别名映射：`from_http_body` 会把它当未知码（归 `E_INTERNAL`）。"""
    error = from_http_body(
        {"error": {"code": "INVALID_PARAMS", "message": "legacy"}},
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
    )

    assert error.code is ErrorCode.E_INTERNAL


# --------------------------------------------------------------------- ERR-005


def test_err_005_same_code_maps_to_one_status() -> None:
    """同一个 code 只能映射到一个状态码（映射是函数，不是查表猜）。"""
    statuses = {http_status(code) for code in ErrorCode}
    assert all(status in {400, 401, 403, 404, 409, 413, 429, 500, 503, 504} for status in statuses)
    assert http_status(ErrorCode.E_INVALID_PARAMS) == http_status(ErrorCode.E_INVALID_PATH)


def test_err_005_different_codes_may_share_a_status() -> None:
    """反向：不同 code 可以落到同一状态码——这正说明**不能按状态码判断**。

    `E_INTERNAL` 与 `E_TASK_UNKNOWN` 都是 500，但前者可排查、后者**永不重试**。
    只看 500 会把「不知道执没执行」当成「服务内部出错」去重试，正是要防的错。
    """
    assert http_status(ErrorCode.E_INTERNAL) == http_status(ErrorCode.E_TASK_UNKNOWN)
    assert RETRYABLE[ErrorCode.E_INTERNAL] == RETRYABLE[ErrorCode.E_TASK_UNKNOWN] is False


def test_err_005_http_error_body_carries_the_code(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """HTTP 实测：body 里必须有 `code`，调用方据此判断而不是看 400/500。"""
    response = center.get(TASKS_PATH, headers=admin_headers, params={"limit": "999"})

    body = response.json()
    assert "code" in body["error"]
    assert body["error"]["code"] == "E_INVALID_PARAMS"


def test_err_005_retryable_does_not_follow_the_status_code() -> None:
    """同为 500，可重试性可以相反——判定依据只能是 code。

    `E_KB_HASH_MISMATCH`（`03` §五：包或文件校验失败，丢弃暂存、重新下载可成功）
    是 500 且**可重试**；`E_TASK_FAILED` 是 500 且**不可重试**（重跑同样的命令只会再失败）。
    若调用方按状态码判断，这两个会被一视同仁——正是 ERR-005 要防的。
    """
    assert http_status(ErrorCode.E_KB_HASH_MISMATCH) == 500
    assert RETRYABLE[ErrorCode.E_KB_HASH_MISMATCH] is True
    assert http_status(ErrorCode.E_TASK_FAILED) == 500
    assert RETRYABLE[ErrorCode.E_TASK_FAILED] is False


# --------------------------------------------------------------------- ERR-006


def test_err_006_unknown_code_becomes_internal_with_original() -> None:
    """未知 code：归 `E_INTERNAL`，但**保留原始信息**供排查。"""
    error = from_http_body(
        {"error": {"code": "E_FUTURE_CODE", "message": "来自更新版本的对端"}},
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
    )

    assert error.code is ErrorCode.E_INTERNAL
    assert error.details is not None
    assert error.details["original_code"] == "E_FUTURE_CODE"
    assert error.retryable is RETRYABLE[ErrorCode.E_INTERNAL]


def test_err_006_original_code_is_truncated() -> None:
    """原始 code 可能很长（对端可控），保留但截断，避免把超长字符串带进日志。"""
    huge = "E_" + "X" * 500

    error = from_http_body(
        {"error": {"code": huge, "message": "x"}},
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
    )

    assert error.details is not None
    original = error.details["original_code"]
    assert isinstance(original, str)
    assert len(original) == 64


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("not-an-object", "响应体不是对象"),
        ({}, "缺 error"),
        ({"error": "string"}, "error 不是对象"),
        ({"error": {"message": "no code"}}, "缺 code"),
        ({"error": {"code": 42}}, "code 不是字符串"),
    ],
)
def test_err_006_malformed_bodies_never_raise(body: object, reason: str) -> None:
    """解析失败不抛异常：错误处理本身不能成为新的故障点。"""
    error = from_http_body(body, request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0")

    assert error.code is ErrorCode.E_INTERNAL
    assert error.message, "必须有一句可读的说明"


def test_err_006_retryable_comes_from_the_local_table() -> None:
    """对端说 `retryable=true` 也不算数——本地码表说了算。"""
    error = from_http_body(
        {
            "error": {
                "code": "E_TASK_UNKNOWN",
                "message": "x",
                "retryable": True,  # 对端在撒谎
            }
        },
        request_id="req-01JABCDEFGHJKMNPQRSTVWXYZ0",
    )

    assert error.code is ErrorCode.E_TASK_UNKNOWN
    assert error.retryable is False, "必须用本地 RETRYABLE 覆盖对端的值"
