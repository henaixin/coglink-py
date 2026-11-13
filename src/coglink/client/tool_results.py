"""MCP 工具结果的统一包装（`03` §1.2、§1.1、MCP-003/004）。

`ljb_*` 与 `kb_*` 共用同一套错误对象与成功/失败判定，避免两个工具组各写一份
`isError` 逻辑。本模块只做结果包装，不持有任何工具实现，也不含网络调用。
"""

from __future__ import annotations

import json

from mcp.types import CallToolResult, TextContent

from coglink.common.ids import new_request_id
from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource

__all__ = [
    "dump_error",
    "failure_result",
    "success_result",
    "to_result",
    "tool_error",
]


def tool_error(
    code: ErrorCode,
    message: str,
    *,
    hint: str | None = None,
    details: dict[str, object] | None = None,
) -> dict[str, object]:
    """工具失败的统一形状：`{"error": {…}}`（`03` §1.2）。

    `retryable` 由码表决定，不在这里手填——手填迟早会和 `RETRYABLE` 表打架。
    `request_id` 用一次性的本地值：工具面是入口，这里生成、全线复用（ERR-002）。
    `details` 只放可执行的元数据（计数、路径样本、原因），不得放正文或凭据。
    """
    object_ = ErrorObject(
        code=code,
        message=message,
        retryable=RETRYABLE[code],
        source=ErrorSource.LOCAL_CLIENT,
        request_id=new_request_id(),
        hint=hint,
        details=details,
    )
    return {"error": object_.to_wire()}


def dump_error(payload: dict[str, object]) -> str:
    """把 `{"error": {…}}` 打成文本 JSON。

    `ensure_ascii=False`：错误消息是中文时不要打成 `\\uXXXX`——
    调试的人看到的是「设备不在线」，不是一串转义。
    """
    return json.dumps(payload, ensure_ascii=False)


def failure_result(payload: dict[str, object]) -> CallToolResult:
    """`MCP-003`：失败 → `is_error=True`，text 是统一错误对象 JSON。"""
    return CallToolResult(
        is_error=True,
        content=[TextContent(type="text", text=dump_error(payload))],
    )


def success_result(payload: dict[str, object]) -> CallToolResult:
    """`MCP-004`：成功 → `is_error=False`，text 与 `structuredContent` 一致。"""
    return CallToolResult(
        is_error=False,
        content=[TextContent(type="text", text=dump_error(payload))],
        structured_content=payload,
    )


def to_result(payload: dict[str, object]) -> CallToolResult:
    """按 `payload` 里有没有 `error` 键决定走失败还是成功分支。

    判据只有一处：`tool_error()` 产出的**一定**是 `{"error": …}`，其余都是成功形状。
    **不猜、不看别的字段**。
    """
    if "error" in payload:
        return failure_result(payload)
    return success_result(payload)
