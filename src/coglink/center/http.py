"""HTTP 边界：`request_id`、统一错误体、JSON 响应（`05` §六、§七）。

这一层只做三件事，不做业务判定：

1. 取 `X-Request-ID`（合法则原样透传，缺失/非法则生成）；
2. 把 `CogLinkError` 压成 `{"error": <统一错误对象>}`，状态码由 `http_status()` 决定；
3. 回写 `X-Request-ID`，保证「响应必须回写」（`05` §六）。

错误体与 WS 的 `error` 帧共用 `ErrorObject.to_wire()`，不另造形状。
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from coglink.common.errors import CogLinkError, error_body, http_status
from coglink.common.request_id import REQUEST_ID_HEADER, coerce_request_id
from coglink.protocol.errors import ErrorCode, ErrorSource

__all__ = [
    "JSON_OBJECT_REQUIRED",
    "error_response",
    "json_response",
    "params_error",
    "read_json_object",
    "request_id_of",
]

#: `05` §六：请求/响应都是 `application/json`，body 必须是 JSON 对象。
JSON_OBJECT_REQUIRED = "请求体必须是 JSON 对象"


def request_id_of(request: Request) -> str:
    """取本请求的关联 ID：合法值原样透传，缺失或非法则生成一个新的。"""
    return coerce_request_id(request.headers.get(REQUEST_ID_HEADER))


def json_response(
    payload: Mapping[str, object], *, status_code: int, request_id: str
) -> JSONResponse:
    return JSONResponse(
        content=dict(payload),
        status_code=status_code,
        headers={REQUEST_ID_HEADER: request_id},
    )


def error_response(error: CogLinkError, *, request_id: str) -> JSONResponse:
    """把业务异常压成对外错误体；`source` 固定为 `center`（只有 center 会这样回包）。"""
    body = error_body(error.to_object(source=ErrorSource.CENTER, request_id=request_id))
    return json_response(body, status_code=http_status(error.code), request_id=request_id)


def _invalid_params(message: str, *, field: str | None = None) -> CogLinkError:
    details: dict[str, object] | None = None if field is None else {"field": field}
    return CogLinkError(ErrorCode.E_INVALID_PARAMS, message, details=details)


def params_error(
    exc: ValidationError | RequestValidationError, *, fallback: str = "<body>"
) -> CogLinkError:
    """把 pydantic 的校验错误压成一条 `E_INVALID_PARAMS`，只带字段路径，不带原值。

    `fallback` 用于「整个对象都不合法」的情形（HTTP 请求体 / WS 帧），此时没有字段路径可言。

    同时接受 `RequestValidationError`：FastAPI 的查询/路径参数校验走的是它（它是
    `ValidationError` 的子类，但 mypy 认的是两个独立声明），两者都用 `.errors()`
    给出同样的 `loc` 结构，没必要复制一份实现。
    """
    first = exc.errors()[0]
    field = ".".join(str(part) for part in first.get("loc", ())) or fallback
    return CogLinkError(
        ErrorCode.E_INVALID_PARAMS,
        f"字段不合法：{field}",
        details={"field": field},
    )


async def read_json_object(request: Request) -> dict[str, object]:
    """读出 JSON 对象；不是对象或不是合法 JSON 都抛 `E_INVALID_PARAMS`。

    手工解析而不依赖 FastAPI 的请求模型：pydantic 的默认校验错误体是 FastAPI 的
    422 结构，与本项目「所有错误都是统一错误对象」的约定不一致。
    """
    raw = await request.body()
    if not raw:
        raise _invalid_params("请求体为空")
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _invalid_params(f"请求体不是合法 JSON：{exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise _invalid_params(JSON_OBJECT_REQUIRED)
    return {str(key): value for key, value in parsed.items()}
