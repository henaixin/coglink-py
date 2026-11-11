"""统一错误码与错误对象（`03` §1.2、§五）。

本模块只提供**契约面**：码表、retryable 归属、错误对象模型。构造与映射逻辑在 P1-01 的
`coglink.common.errors`，这里不出现任何传输层或业务逻辑。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from coglink.common.redact import sanitize


class ErrorCode(StrEnum):
    """`03` §五 全量 46 个码。新增错误必须同时改码表和契约测试。"""

    # §5.1 通用、认证与协议
    E_INVALID_PARAMS = "E_INVALID_PARAMS"
    E_INVALID_PATH = "E_INVALID_PATH"
    E_PAYLOAD_TOO_LARGE = "E_PAYLOAD_TOO_LARGE"
    E_NOT_FOUND = "E_NOT_FOUND"
    E_AUTH_UNAUTHORIZED = "E_AUTH_UNAUTHORIZED"
    E_AUTH_FORBIDDEN = "E_AUTH_FORBIDDEN"
    E_DEVICE_RESET = "E_DEVICE_RESET"
    E_DEVICE_EVICTED = "E_DEVICE_EVICTED"
    E_CONFLICT = "E_CONFLICT"
    E_IDEMPOTENCY_CONFLICT = "E_IDEMPOTENCY_CONFLICT"
    E_RATE_LIMITED = "E_RATE_LIMITED"
    E_PROTOCOL_VERSION = "E_PROTOCOL_VERSION"
    E_CAPABILITY = "E_CAPABILITY"
    E_KEY_VERSION = "E_KEY_VERSION"
    E_TTL_EXCEED = "E_TTL_EXCEED"
    E_UNAVAILABLE = "E_UNAVAILABLE"
    E_INTERNAL = "E_INTERNAL"

    # §5.2 设备、会话与任务
    E_DEVICE_NOT_FOUND = "E_DEVICE_NOT_FOUND"
    E_DEVICE_OFFLINE = "E_DEVICE_OFFLINE"
    E_SESSION_EXPIRED = "E_SESSION_EXPIRED"
    E_SESSION_PEER_GONE = "E_SESSION_PEER_GONE"
    E_SESSION_SERVER_GONE = "E_SESSION_SERVER_GONE"
    E_SESSION_FOREIGN = "E_SESSION_FOREIGN"
    E_TASK_NOT_STARTED = "E_TASK_NOT_STARTED"
    E_TASK_UNKNOWN = "E_TASK_UNKNOWN"
    E_TASK_FAILED = "E_TASK_FAILED"
    E_TASK_CANCELLED = "E_TASK_CANCELLED"
    E_BUSY = "E_BUSY"

    # §5.3 知识库、同步与管理
    E_KB_VERSION_NOT_FOUND = "E_KB_VERSION_NOT_FOUND"
    E_KB_VERSION_INCOMPATIBLE = "E_KB_VERSION_INCOMPATIBLE"
    E_KB_BASE_VERSION_CONFLICT = "E_KB_BASE_VERSION_CONFLICT"
    E_KB_SYNC_UNAVAILABLE = "E_KB_SYNC_UNAVAILABLE"
    E_KB_SYNC_TIMEOUT = "E_KB_SYNC_TIMEOUT"
    E_KB_HASH_MISMATCH = "E_KB_HASH_MISMATCH"
    E_KB_INDEX_CORRUPT = "E_KB_INDEX_CORRUPT"
    E_KB_REVISION_CONFLICT = "E_KB_REVISION_CONFLICT"
    E_KB_SUBMISSION_STATE = "E_KB_SUBMISSION_STATE"
    E_KB_PATH_MISSING = "E_KB_PATH_MISSING"
    E_KB_UNCOMMITTED = "E_KB_UNCOMMITTED"
    E_EXTRACT_UNSUPPORTED = "E_EXTRACT_UNSUPPORTED"
    E_EXTRACT_FAILED = "E_EXTRACT_FAILED"

    # §5.4 设备登记（POST /api/v1/edge/enroll，不经过 MCP）
    E_EDGE_TOKEN = "E_EDGE_TOKEN"
    E_EDGE_ENROLL_RATE = "E_EDGE_ENROLL_RATE"
    E_EDGE_ENROLL_CONFLICT = "E_EDGE_ENROLL_CONFLICT"
    E_EDGE_NET = "E_EDGE_NET"
    E_EDGE_QUOTA = "E_EDGE_QUOTA"


class ErrorSource(StrEnum):
    """错误的产生位置（`03` §1.2）。"""

    LOCAL_CLIENT = "local-client"
    CENTER = "center"
    EDGE_AGENT = "edge-agent"


#: `03` §五 的 retryable 列。码表是唯一判据，调用方不得自行改写。
RETRYABLE: Mapping[ErrorCode, bool] = {
    ErrorCode.E_INVALID_PARAMS: False,
    ErrorCode.E_INVALID_PATH: False,
    ErrorCode.E_PAYLOAD_TOO_LARGE: False,
    ErrorCode.E_NOT_FOUND: False,
    ErrorCode.E_AUTH_UNAUTHORIZED: False,
    ErrorCode.E_AUTH_FORBIDDEN: False,
    ErrorCode.E_DEVICE_RESET: False,
    ErrorCode.E_DEVICE_EVICTED: False,
    ErrorCode.E_CONFLICT: False,
    ErrorCode.E_IDEMPOTENCY_CONFLICT: False,
    ErrorCode.E_RATE_LIMITED: True,
    ErrorCode.E_PROTOCOL_VERSION: False,
    ErrorCode.E_CAPABILITY: False,
    ErrorCode.E_KEY_VERSION: False,
    ErrorCode.E_TTL_EXCEED: False,
    ErrorCode.E_UNAVAILABLE: True,
    ErrorCode.E_INTERNAL: False,
    ErrorCode.E_DEVICE_NOT_FOUND: True,
    ErrorCode.E_DEVICE_OFFLINE: True,
    ErrorCode.E_SESSION_EXPIRED: True,
    ErrorCode.E_SESSION_PEER_GONE: True,
    ErrorCode.E_SESSION_SERVER_GONE: True,
    ErrorCode.E_SESSION_FOREIGN: False,
    ErrorCode.E_TASK_NOT_STARTED: True,
    ErrorCode.E_TASK_UNKNOWN: False,
    ErrorCode.E_TASK_FAILED: False,
    ErrorCode.E_TASK_CANCELLED: False,
    ErrorCode.E_BUSY: True,
    ErrorCode.E_KB_VERSION_NOT_FOUND: False,
    ErrorCode.E_KB_VERSION_INCOMPATIBLE: False,
    ErrorCode.E_KB_BASE_VERSION_CONFLICT: False,
    ErrorCode.E_KB_SYNC_UNAVAILABLE: True,
    ErrorCode.E_KB_SYNC_TIMEOUT: True,
    ErrorCode.E_KB_HASH_MISMATCH: True,
    ErrorCode.E_KB_INDEX_CORRUPT: True,
    ErrorCode.E_KB_REVISION_CONFLICT: False,
    ErrorCode.E_KB_SUBMISSION_STATE: False,
    ErrorCode.E_KB_PATH_MISSING: False,
    ErrorCode.E_KB_UNCOMMITTED: True,
    ErrorCode.E_EXTRACT_UNSUPPORTED: False,
    ErrorCode.E_EXTRACT_FAILED: False,
    ErrorCode.E_EDGE_TOKEN: False,
    ErrorCode.E_EDGE_ENROLL_RATE: True,
    ErrorCode.E_EDGE_ENROLL_CONFLICT: False,
    ErrorCode.E_EDGE_NET: True,
    ErrorCode.E_EDGE_QUOTA: False,
}


class ErrorObject(BaseModel):
    """MCP、WS、HTTP、管理页面、中心端 Agent 共用的同一个逻辑错误对象。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: ErrorCode
    message: str
    retryable: bool
    source: ErrorSource
    request_id: str
    hint: str | None = None
    details: dict[str, object] | None = None

    @model_validator(mode="before")
    @classmethod
    def _filter_sensitive_details(cls, data: object) -> object:
        """`03` §一：`details` 禁止放密码、token、正文 → 构造即过滤（ERR-003 的实现面）。

        放在**模型入口**而不是某个调用点：MCP / WS / HTTP / 页面四条出口都从这里建对象，
        只在其中一条上加过滤，另外三条照样会漏。过滤而非拒绝——拒绝会把「有个字段没脱敏」
        这种实现疏漏升级成 500，比掩码更糟。
        """
        if not isinstance(data, Mapping):
            return data
        details = data.get("details")
        if not isinstance(details, Mapping):
            return data
        filtered = dict(data)
        filtered["details"] = sanitize(details)
        return filtered

    @model_validator(mode="after")
    def _retryable_must_match_table(self) -> Self:
        expected = RETRYABLE[self.code]
        if self.retryable is not expected:
            raise ValueError(
                f"{self.code} 的 retryable 必须是 {expected}（`03` §五 码表），"
                f"实际传入 {self.retryable}"
            )
        return self

    def to_wire(self) -> dict[str, object]:
        """传输形态：`hint` / `details` 为可选字段，缺省时不出现在 JSON 里。

        MCP、WS、HTTP 三种包装都必须走这里，避免同一对象出现两种形状。
        """
        return self.model_dump(mode="json", exclude_none=True)
