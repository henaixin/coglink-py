"""统一错误对象的构造、映射与 HTTP 包装（`03` §1.2、`05` §六、§七）。

分工：

- `protocol/errors.py`（P0-02）是**契约面**：码表、`retryable` 归属、`ErrorObject` 模型。
- 本模块是**落地层**：抛错用的异常、码到 HTTP 状态码的映射、以及 HTTP body 的收发。

`03` §1.2 只给出「错误类别 → 状态码」的 10 条规则，不给逐码映射，因此这里先为 46 个码各归一类，
再由类别查状态码。归类的依据是 `03` §五 每个码的「含义」列；拿不到足够依据的个别码（多为纯 WS 码，
HTTP 上不会出现）取语义最近的一类，逐条记录在 `IMPLEMENTATION-NOTES.md`。
状态码只做传输层提示，调用方一律按 body 里的 `code` 判断（`03` §1.2 末段）。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Final

from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource

__all__ = [
    "CATEGORY",
    "HTTP_STATUS",
    "CogLinkError",
    "ErrorCategory",
    "error_body",
    "from_http_body",
    "http_status",
]


class ErrorCategory(StrEnum):
    """`03` §1.2 末段列出的十类错误，与十个 HTTP 状态码一一对应。"""

    INVALID_PARAMS = "invalid_params"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    DEPENDENCY_TIMEOUT = "dependency_timeout"
    INTERNAL = "internal"


#: 类别 → HTTP 状态码，逐条对应 `03` §1.2 末段那一句话的十个分句。
HTTP_STATUS: Mapping[ErrorCategory, int] = {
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

#: 46 个码的归类。新增码必须同时在这里给出类别（`03` §五 末段：新增错误要同时改码表和契约测试）。
CATEGORY: Mapping[ErrorCode, ErrorCategory] = {
    # 参数错误：入参本身不成立
    ErrorCode.E_INVALID_PARAMS: ErrorCategory.INVALID_PARAMS,
    ErrorCode.E_INVALID_PATH: ErrorCategory.INVALID_PARAMS,
    ErrorCode.E_TTL_EXCEED: ErrorCategory.INVALID_PARAMS,
    ErrorCode.E_EXTRACT_UNSUPPORTED: ErrorCategory.INVALID_PARAMS,
    # 未认证：没有凭据、凭据失效或身份已被作废
    ErrorCode.E_AUTH_UNAUTHORIZED: ErrorCategory.UNAUTHORIZED,
    ErrorCode.E_DEVICE_RESET: ErrorCategory.UNAUTHORIZED,
    ErrorCode.E_DEVICE_EVICTED: ErrorCategory.UNAUTHORIZED,
    ErrorCode.E_EDGE_TOKEN: ErrorCategory.UNAUTHORIZED,
    # 无权限：身份有效但角色/资源范围/对端能力不允许
    ErrorCode.E_AUTH_FORBIDDEN: ErrorCategory.FORBIDDEN,
    ErrorCode.E_CAPABILITY: ErrorCategory.FORBIDDEN,
    ErrorCode.E_SESSION_FOREIGN: ErrorCategory.FORBIDDEN,
    # 资源不存在
    ErrorCode.E_NOT_FOUND: ErrorCategory.NOT_FOUND,
    ErrorCode.E_DEVICE_NOT_FOUND: ErrorCategory.NOT_FOUND,
    ErrorCode.E_KB_VERSION_NOT_FOUND: ErrorCategory.NOT_FOUND,
    ErrorCode.E_KB_PATH_MISSING: ErrorCategory.NOT_FOUND,
    # 版本 / 状态冲突
    ErrorCode.E_CONFLICT: ErrorCategory.CONFLICT,
    ErrorCode.E_IDEMPOTENCY_CONFLICT: ErrorCategory.CONFLICT,
    ErrorCode.E_PROTOCOL_VERSION: ErrorCategory.CONFLICT,
    ErrorCode.E_KEY_VERSION: ErrorCategory.CONFLICT,
    ErrorCode.E_SESSION_EXPIRED: ErrorCategory.CONFLICT,
    ErrorCode.E_SESSION_PEER_GONE: ErrorCategory.CONFLICT,
    ErrorCode.E_SESSION_SERVER_GONE: ErrorCategory.CONFLICT,
    ErrorCode.E_TASK_CANCELLED: ErrorCategory.CONFLICT,
    ErrorCode.E_KB_VERSION_INCOMPATIBLE: ErrorCategory.CONFLICT,
    ErrorCode.E_KB_BASE_VERSION_CONFLICT: ErrorCategory.CONFLICT,
    ErrorCode.E_KB_REVISION_CONFLICT: ErrorCategory.CONFLICT,
    ErrorCode.E_KB_SUBMISSION_STATE: ErrorCategory.CONFLICT,
    ErrorCode.E_KB_UNCOMMITTED: ErrorCategory.CONFLICT,
    ErrorCode.E_EDGE_ENROLL_CONFLICT: ErrorCategory.CONFLICT,
    ErrorCode.E_EDGE_QUOTA: ErrorCategory.CONFLICT,
    # 请求体过大
    ErrorCode.E_PAYLOAD_TOO_LARGE: ErrorCategory.PAYLOAD_TOO_LARGE,
    # 限流
    ErrorCode.E_RATE_LIMITED: ErrorCategory.RATE_LIMITED,
    ErrorCode.E_EDGE_ENROLL_RATE: ErrorCategory.RATE_LIMITED,
    # 暂时不可用：背压、对端离线、依赖不可达
    ErrorCode.E_UNAVAILABLE: ErrorCategory.UNAVAILABLE,
    ErrorCode.E_DEVICE_OFFLINE: ErrorCategory.UNAVAILABLE,
    ErrorCode.E_BUSY: ErrorCategory.UNAVAILABLE,
    ErrorCode.E_KB_SYNC_UNAVAILABLE: ErrorCategory.UNAVAILABLE,
    ErrorCode.E_EDGE_NET: ErrorCategory.UNAVAILABLE,
    # 依赖超时
    ErrorCode.E_KB_SYNC_TIMEOUT: ErrorCategory.DEPENDENCY_TIMEOUT,
    ErrorCode.E_TASK_NOT_STARTED: ErrorCategory.DEPENDENCY_TIMEOUT,
    # 未分类内部错误
    ErrorCode.E_INTERNAL: ErrorCategory.INTERNAL,
    ErrorCode.E_TASK_UNKNOWN: ErrorCategory.INTERNAL,
    ErrorCode.E_TASK_FAILED: ErrorCategory.INTERNAL,
    ErrorCode.E_KB_HASH_MISMATCH: ErrorCategory.INTERNAL,
    ErrorCode.E_KB_INDEX_CORRUPT: ErrorCategory.INTERNAL,
    ErrorCode.E_EXTRACT_FAILED: ErrorCategory.INTERNAL,
}

#: 只有这十个状态码会被用到；测试按这条断言，防止悄悄引入 418 之类的自定义码。
_ALLOWED_STATUSES: Final = frozenset(HTTP_STATUS.values())


def http_status(code: ErrorCode) -> int:
    """码 → HTTP 状态码。唯一来源是 `03` §1.2 的类别表。"""
    return HTTP_STATUS[CATEGORY[code]]


class CogLinkError(Exception):
    """抛错处使用的异常：只带业务信息，不带传输上下文。

    `source` 与 `request_id` 在**边界**才确定（HTTP 层知道请求头，WS 层知道帧），
    所以由 `to_object()` 传入，避免抛错点上出现「先编一个 request_id 再说」。
    """

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details

    @property
    def retryable(self) -> bool:
        """`03` §1.3：是否允许系统自动重试，由码表决定，调用方不得改写。"""
        return RETRYABLE[self.code]

    def to_object(self, *, source: ErrorSource | str, request_id: str) -> ErrorObject:
        """补上边界才知道的两个字段，得到可传输的统一错误对象。"""
        if not request_id:
            raise ValueError("request_id 必填（`03` §1.2）")
        return ErrorObject(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            source=source,
            request_id=request_id,
            hint=self.hint,
            details=self.details,
        )


def error_body(error: ErrorObject) -> dict[str, object]:
    """`03` §1.2：HTTP body 为 `{"error": {...}}`。WS 的 `error` 帧直接放 `to_wire()`。"""
    return {"error": error.to_wire()}


def _internal(
    reason: str, *, request_id: str, details: dict[str, object] | None = None
) -> ErrorObject:
    """解析失败时合成的 `E_INTERNAL`：不抛异常，让调用方有对象可上报。"""
    payload: dict[str, object] = {"reason": reason}
    if details:
        payload.update(details)
    return ErrorObject(
        code=ErrorCode.E_INTERNAL,
        message=f"无法解析对端返回的错误对象：{reason}",
        retryable=RETRYABLE[ErrorCode.E_INTERNAL],
        source=ErrorSource.CENTER,
        request_id=request_id,
        details=payload,
    )


def _details_of(raw: object) -> dict[str, object] | None:
    """`details` 必须是对象；数组/标量一律丢弃，不做字符串化伪造。"""
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    return None


def _text(raw: object) -> str | None:
    return raw if isinstance(raw, str) else None


def from_http_body(
    body: object,
    *,
    request_id: str,
    source: ErrorSource | str = ErrorSource.CENTER,
) -> ErrorObject:
    """解析中心的 HTTP 错误响应（`03` §1.2 的「中心端 Agent」一行）。

    读取侧故意宽容：对端字段缺失、类型不对、码不认识，都转成 `E_INTERNAL` 并把原因放进
    `details`，不让解析器自己抛错——否则「错误处理」本身成了新的故障点。
    两条不宽容：`retryable` 一律以本地码表为准；`details` 非对象即丢弃（`ERR-003` 的前置）。
    """
    if not isinstance(body, Mapping):
        return _internal("响应体不是 JSON 对象", request_id=request_id)

    raw_error = body.get("error")
    if raw_error is None:
        return _internal("响应体缺少 error 对象", request_id=request_id)
    if not isinstance(raw_error, Mapping):
        return _internal("error 字段不是对象", request_id=request_id)

    raw_code = raw_error.get("code")
    if not isinstance(raw_code, str):
        return _internal(
            "code 缺失或不是字符串",
            request_id=request_id,
            details={"original_code": str(raw_code)[:64]},
        )
    try:
        code = ErrorCode(raw_code)
    except ValueError:
        # ERR-006：未知码归 E_INTERNAL，但原始信息留给排查（截断，避免回显超长可控字符串）。
        return _internal(
            "code 不在码表内",
            request_id=request_id,
            details={"original_code": raw_code[:64]},
        )

    fallback_source = source if isinstance(source, ErrorSource) else ErrorSource(source)
    raw_source = raw_error.get("source")
    parsed_source = fallback_source
    if isinstance(raw_source, str):
        try:
            parsed_source = ErrorSource(raw_source)
        except ValueError:
            parsed_source = fallback_source

    raw_request_id = raw_error.get("request_id")
    resolved_request_id = (
        raw_request_id if isinstance(raw_request_id, str) and raw_request_id else request_id
    )

    message = _text(raw_error.get("message"))
    return ErrorObject(
        code=code,
        message=message if message is not None else str(raw_error.get("message") or ""),
        retryable=RETRYABLE[code],
        source=parsed_source,
        request_id=resolved_request_id,
        hint=_text(raw_error.get("hint")),
        details=_details_of(raw_error.get("details")),
    )
