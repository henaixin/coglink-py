"""`http_request` 动作：发一次 HTTP(S) 请求并回报状态码、头与有界正文（R7 / P7-02）。

**它是 `ljb_call(action="http_request", params=…)` 的一个 action，不是新的 MCP 工具。**

四条硬边界（对应 PERF-005 与 `05` 的安全要求）：

1. **只允许 `http/https`**。`file://`、`ftp://` 在参数解析阶段就拒，重定向目标也再判一次；
2. **正文有界读取**：最多累积 64 KiB，超出置 `body_truncated=true` 并**停止读取**，
   不把整个响应读进内存；
3. **不跟随超过 5 跳**，且不自动发送/保存 cookie（我们从不设置 Cookie 头）；
4. **超时用 `E_TASK_FAILED`**：冻结的 46 个错误码里没有 `E_TASK_TIMEOUT`（`03` §五），
   与 `exec` / `ssh_exec` 同口径，用 `details.timed_out` 区分。

请求体与 URL 都不进日志，只记长度与 SHA-256。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from coglink.common.log import get_logger
from coglink.common.redact import MASK, is_sensitive_key
from coglink.edge.runner import ProgressSink
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

logger = get_logger(__name__)

#: 动作名，与 `LANE_BY_ACTION` / center 的 `SUPPORTED_ACTIONS` 一致。
HTTP_REQUEST: Final = "http_request"

#: `timeout_ms` 缺省值与上限。
DEFAULT_TIMEOUT_MS: Final = 30_000
MAX_TIMEOUT_MS: Final = 120_000

#: 响应正文最多回传的字节数。
BODY_LIMIT_BYTES: Final = 64 * 1024

#: 请求体上限（`11` §8.3 的 1 MiB）。
MAX_REQUEST_BODY_BYTES: Final = 1024 * 1024

#: 重定向最多跟几跳。
MAX_REDIRECTS: Final = 5

#: 允许的协议。
ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})

#: 需要跟 `Location` 的状态码。
REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})

#: 响应头里不应回传给控制端的敏感项（`11` §8.3）。
SENSITIVE_RESPONSE_HEADERS: Final[frozenset[str]] = frozenset({"set-cookie"})


# --------------------------------------------------------------------- 参数


class ParamError(ValueError):
    """参数不合法。携带一句人读说明，直接进 `E_INVALID_PARAMS` 的 message。"""


@dataclass(frozen=True, slots=True)
class HttpParams:
    """校验后的请求参数。"""

    url: str
    method: str
    headers: dict[str, str] | None
    body: str | None
    timeout_ms: int
    tls_verify: bool


def _parse_url(params: dict[str, object]) -> str:
    raw = params.get("url")
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError("url 必须是非空字符串")
    url = raw.strip()
    if "\x00" in url or any(char in url for char in "\r\n"):
        raise ParamError("url 不能包含控制字符")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise ParamError(f"url 只允许 http/https，实际 {parsed.scheme or '<空>'}")
    if not parsed.netloc:
        raise ParamError("url 缺少主机名")
    return url


def _parse_method(params: dict[str, object]) -> str:
    raw = params.get("method", "GET")
    if not isinstance(raw, str) or not raw.strip():
        raise ParamError("method 必须是非空字符串")
    method = raw.strip()
    if not method.isascii() or not method.isalpha():
        raise ParamError("method 只能是字母")
    return method.upper()


def _parse_headers(params: dict[str, object]) -> dict[str, str] | None:
    raw = params.get("headers")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ParamError("headers 必须是对象")
    headers: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ParamError("headers 的键必须是非空字符串")
        if not isinstance(value, str):
            raise ParamError("headers 的值必须是字符串")
        if any(char in key for char in "\r\n:") or any(char in value for char in "\r\n"):
            raise ParamError("headers 不能包含换行或冒号注入")
        headers[key] = value
    return headers


def _parse_body(params: dict[str, object]) -> str | None:
    raw = params.get("body")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError("body 必须是字符串")
    if len(raw.encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
        raise ParamError(f"body 最大 {MAX_REQUEST_BODY_BYTES} 字节")
    return raw


def _parse_timeout_ms(params: dict[str, object]) -> int:
    raw = params.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ParamError("timeout_ms 必须是整数毫秒")
    if raw <= 0:
        raise ParamError(f"timeout_ms 必须为正，实际 {raw}")
    # 契约：越界按上限截断，不报错。
    return min(raw, MAX_TIMEOUT_MS)


def _parse_tls_verify(params: dict[str, object]) -> bool:
    raw = params.get("tls_verify", True)
    if not isinstance(raw, bool):
        raise ParamError("tls_verify 必须是布尔值")
    return raw


def parse_params(params: dict[str, object]) -> HttpParams:
    """解析并校验参数。任何不合规都抛 `ParamError`。"""
    return HttpParams(
        url=_parse_url(params),
        method=_parse_method(params),
        headers=_parse_headers(params),
        body=_parse_body(params),
        timeout_ms=_parse_timeout_ms(params),
        tls_verify=_parse_tls_verify(params),
    )


# --------------------------------------------------------------------- 错误对象


def invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"http_request 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint='形如 {"url": "http://192.0.2.10:8080/health", "method": "GET"}',
    )


def task_failed_error(
    request_id: str, message: str, *, details: dict[str, object] | None = None
) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_TASK_FAILED,
        message=message,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        details=details,
    )


#: httpx 的常见传输异常 → 稳定的 snake_case 诊断名（类名直转会是 `ConnectError`）。
_ERROR_TYPES: Final[dict[str, str]] = {
    "ConnectError": "connect_error",
    "ConnectTimeout": "connect_timeout",
    "ReadTimeout": "read_timeout",
    "WriteTimeout": "write_timeout",
    "PoolTimeout": "pool_timeout",
    "ReadError": "read_error",
    "WriteError": "write_error",
    "ProxyError": "proxy_error",
    "UnsupportedProtocol": "unsupported_protocol",
    "TooManyRedirects": "too_many_redirects",
    "InvalidURL": "invalid_url",
}


def error_type_name(exc: BaseException) -> str:
    """把异常类名折成可读的错误类型（`ConnectError` → `connect_error`）。"""
    name = type(exc).__name__
    return _ERROR_TYPES.get(name, name.lower())


def diagnostic_url(url: str) -> str:
    """失败诊断用的目标 URL：只保留主机/路径/参数名，敏感 query 值一律掩码。"""
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    masked = [(key, MASK if is_sensitive_key(key) else value) for key, value in pairs]
    query = urlencode(masked, doseq=True, safe="*")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


# --------------------------------------------------------------------- 执行


@dataclass(frozen=True, slots=True)
class HttpOutcome:
    """请求结果的纯数据视图。`headers` 的键统一小写，已过滤敏感响应头。"""

    status: int
    headers: dict[str, str]
    body: bytes
    body_truncated: bool
    duration_ms: int


def _is_allowed_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme.lower() in ALLOWED_SCHEMES and bool(parsed.netloc)


async def _read_bounded(response: httpx.Response) -> tuple[bytes, bool]:
    """边读边丢：最多保留 `BODY_LIMIT_BYTES`，读到上限后立即停止。"""
    kept = bytearray()
    truncated = False
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = BODY_LIMIT_BYTES - len(kept)
        if remaining <= 0:
            truncated = True
            break
        take = min(remaining, len(chunk))
        kept.extend(chunk[:take])
        if len(chunk) > take:
            truncated = True
            break
    return bytes(kept), truncated


def _response_headers(response: httpx.Response) -> dict[str, str]:
    """响应头转小写字典；同名多值用逗号合并；`Set-Cookie` 不回传。"""
    headers: dict[str, str] = {}
    for key, value in response.headers.multi_items():
        lower = key.lower()
        if lower in SENSITIVE_RESPONSE_HEADERS:
            continue
        headers[lower] = f"{headers[lower]}, {value}" if lower in headers else value
    return headers


async def _execute(params: HttpParams) -> HttpOutcome:
    """按最多 `MAX_REDIRECTS` 跳手动跟随重定向，正文有界读取。"""
    started = time.monotonic()
    body = params.body.encode("utf-8") if params.body is not None else None
    url = params.url
    method = params.method

    # 总预算包住整条重定向链，而不是每个请求各给一份 timeout。
    async with asyncio.timeout(params.timeout_ms / 1000):
        async with httpx.AsyncClient(
            follow_redirects=False,
            verify=params.tls_verify,
            trust_env=False,
            timeout=httpx.Timeout(params.timeout_ms / 1000),
        ) as client:
            for hop in range(MAX_REDIRECTS + 1):
                # `05` 的安全要求：不自动发送 cookie。httpx 默认会把上一跳的
                # Set-Cookie 存进 client 的 cookie jar 并在下一跳带上，这里每跳清空。
                client.cookies.clear()
                async with client.stream(
                    method, url, headers=params.headers, content=body
                ) as response:
                    location = response.headers.get("location")
                    if (
                        response.status_code in REDIRECT_STATUSES
                        and location
                        and hop < MAX_REDIRECTS
                    ):
                        target = urljoin(url, location)
                        if not _is_allowed_url(target):
                            # 重定向到非 http(s)：停在这里，把 3xx 原样回传，绝不发起请求。
                            return _outcome(response, await _read_bounded(response), started)
                        url = target
                        if response.status_code == 303:
                            method = "GET"
                            body = None
                        continue

                    data, truncated = await _read_bounded(response)
                    return HttpOutcome(
                        status=response.status_code,
                        headers=_response_headers(response),
                        body=data,
                        body_truncated=truncated,
                        duration_ms=max(int((time.monotonic() - started) * 1000), 0),
                    )

    raise AssertionError("重定向循环未返回结果")  # pragma: no cover - 循环必有出口


def _outcome(response: httpx.Response, data: tuple[bytes, bool], started: float) -> HttpOutcome:
    body, truncated = data
    return HttpOutcome(
        status=response.status_code,
        headers=_response_headers(response),
        body=body,
        body_truncated=truncated,
        duration_ms=max(int((time.monotonic() - started) * 1000), 0),
    )


# --------------------------------------------------------------------- handler


def _log_params(params: HttpParams) -> None:
    """只记长度与哈希；请求体与 URL 明文绝不进日志。"""
    parsed = urlsplit(params.url)
    body = params.body or ""
    logger.info(
        "http_request 开始",
        method=params.method,
        scheme=parsed.scheme.lower(),
        host=parsed.hostname or "",
        port=parsed.port,
        url_length=len(params.url),
        url_sha256=hashlib.sha256(params.url.encode("utf-8")).hexdigest(),
        body_length=len(body.encode("utf-8")),
        body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        header_count=len(params.headers or {}),
        timeout_ms=params.timeout_ms,
        tls_verify=params.tls_verify,
    )


async def http_request_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`http_request` 的 handler。参数错、超时、网络错误都折成结果帧。"""
    try:
        params = parse_params(task.params)
    except ParamError as exc:
        logger.info("http_request 参数非法", task_id=task.task_id, detail=str(exc))
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=invalid_params_error(task.request_id, str(exc)),
        )

    _log_params(params)
    await sink.report("requesting", params.method)

    try:
        outcome = await _execute(params)
    except asyncio.CancelledError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        logger.info("http_request 超时", task_id=task.task_id, timeout_ms=params.timeout_ms)
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=task_failed_error(
                task.request_id,
                "请求超时",
                details={"timed_out": True, "timeout_ms": params.timeout_ms},
            ),
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.info(
            "http_request 失败",
            task_id=task.task_id,
            error_type=type(exc).__name__,
        )
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=task_failed_error(
                task.request_id,
                "请求执行失败",
                details={
                    "reachable": False,
                    "error_type": error_type_name(exc),
                    "url": diagnostic_url(params.url),
                },
            ),
        )

    data: dict[str, object] = {
        "status": outcome.status,
        "headers": outcome.headers,
        "body": outcome.body.decode("utf-8", errors="replace"),
        "body_truncated": outcome.body_truncated,
        "duration_ms": outcome.duration_ms,
    }
    logger.info(
        "http_request 结束",
        task_id=task.task_id,
        status=outcome.status,
        duration_ms=outcome.duration_ms,
        body_bytes=len(outcome.body),
        body_truncated=outcome.body_truncated,
    )
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data=data,
    )


__all__ = [
    "BODY_LIMIT_BYTES",
    "DEFAULT_TIMEOUT_MS",
    "HTTP_REQUEST",
    "MAX_REDIRECTS",
    "MAX_REQUEST_BODY_BYTES",
    "MAX_TIMEOUT_MS",
    "HttpParams",
    "ParamError",
    "http_request_action",
    "parse_params",
]
