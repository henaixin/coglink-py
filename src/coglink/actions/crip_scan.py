"""Scanning for the ``crip_scan`` action (P10-03a / P10-03d).

The scan core stays pure: the network fetch and the per-file extraction are
injected. The handler at the bottom wires it to HTTP, login and results.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import httpx

from coglink.actions import crip_call
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

if TYPE_CHECKING:
    from coglink.edge.runner import ProgressSink

MAX_FILE_BYTES = 16 * 1024 * 1024
_SCAN_CONCURRENCY = 2
DEFAULT_MAX_FILES = 300
MAX_MAX_FILES = 600
MAX_SUMMARY_BYTES = 200 * 1024

_LOGIN_PATH = "/app/main-app/user/login"
_REGISTRY_PATH = "/mc/install_app_config"
_SCRIPT_SRC_RE = re.compile(
    r"""<script\b[^>]*\bsrc\s*=\s*["'](?P<src>/app/main-app/[^"']+\.js)["']""",
    re.IGNORECASE,
)
_SUBAPP_SCRIPT_RE = r"""<script\b[^>]*\bsrc\s*=\s*["'](?P<src>/app/(?P<app>{app})/[^"']+\.js)["']"""
_ALLOWED_INCLUDE = frozenset({"menu", "routes", "apis"})
_ALLOWED_TARGET = frozenset({"edge", "client"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_DEFAULT_TIMEOUT_MS = 30_000
_MAX_TIMEOUT_MS = 120_000

_PIPELINE_SLOTS: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _pipeline_slot() -> asyncio.Semaphore:
    """Global fetch→decode→extract slots per event loop (P10-008 v8).

    Two bundles may be in flight: a 16 MiB bundle peaks at 32 MiB while
    ``bytes`` and the decoded ``str`` coexist, so the worst case is
    ``2 × 32 MiB``, accepted against the 80 MiB threshold.
    """
    loop = asyncio.get_running_loop()
    slot = _PIPELINE_SLOTS.get(loop)
    if slot is None:
        slot = asyncio.Semaphore(_SCAN_CONCURRENCY)
        _PIPELINE_SLOTS[loop] = slot
    return slot


class ScanParamError(ValueError):
    """Raised when the caller-supplied scan parameters are not usable."""


@dataclass(frozen=True, slots=True)
class ScanParams:
    base_url: str
    username: str
    password: str
    max_files: int = DEFAULT_MAX_FILES
    include: frozenset[str] = frozenset({"menu", "routes", "apis"})
    timeout_ms: int = 30_000
    target: str | None = None


class ScanHttpError(RuntimeError):
    """Transport-level failure.

    ``kind`` is ``timeout``, ``reachable``, ``auth``, ``platform`` (5xx with a
    business ``errorCode``) or ``too_large`` (streamed past ``MAX_FILE_BYTES``).
    """

    def __init__(
        self, kind: str, message: str | None = None, *, code: int | str | None = None
    ) -> None:
        super().__init__(message or kind)
        self.kind = kind
        self.code = code


def _body_error_code(payload: object) -> int | str | None:
    """Return the first ``errorCode`` in a JSON body, preferring ``data.errorCode``."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    for source in (data, payload):
        if not isinstance(source, dict):
            continue
        value = source.get("errorCode")
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            continue
        return value
    return None


def _maybe_json(data: bytes) -> object:
    """Parse a body only when it plausibly is a JSON object."""
    if not data[:64].lstrip().startswith(b"{"):
        return None
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return None


def _require_text(params: dict[str, object], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ScanParamError(f"{key} is required and must be a non-empty string")
    return value


def _require_credential(params: dict[str, object], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ScanParamError(f"{key} is required and must be a non-empty string")
    if "\x00" in value:
        raise ScanParamError(f"{key} must not contain NUL bytes")
    return value


def _optional_positive_int(params: dict[str, object], key: str, default: int) -> int:
    value = params.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScanParamError(f"{key} must be a positive integer")
    if value <= 0:
        raise ScanParamError(f"{key} must be a positive integer")
    return value


def _parse_include(params: dict[str, object]) -> frozenset[str]:
    value = params.get("include")
    if value is None:
        return frozenset(_ALLOWED_INCLUDE)
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise ScanParamError("include must be an iterable of menu/routes/apis")
    items = list(value)
    for item in items:
        if not isinstance(item, str) or item not in _ALLOWED_INCLUDE:
            raise ScanParamError("include entries must be one of menu, routes, apis")
    return frozenset(items)


def _parse_target(params: dict[str, object]) -> str | None:
    value = params.get("target")
    if value is None:
        return None
    if not isinstance(value, str) or value not in _ALLOWED_TARGET:
        raise ScanParamError("target must be either edge or client")
    return value


def parse_scan_params(params: dict[str, object]) -> ScanParams:
    """Validate a raw parameter mapping into :class:`ScanParams`."""
    base_url = _require_text(params, "base_url")
    split = urlsplit(base_url)
    if split.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ScanParamError("base_url must use the http or https scheme")
    if not split.hostname:
        raise ScanParamError("base_url must include a hostname")

    username = _require_credential(params, "username")
    password = _require_credential(params, "password")

    max_files = _optional_positive_int(params, "max_files", DEFAULT_MAX_FILES)
    if max_files > MAX_MAX_FILES:
        raise ScanParamError(f"max_files must not exceed {MAX_MAX_FILES}")

    timeout_ms = min(
        _optional_positive_int(params, "timeout_ms", _DEFAULT_TIMEOUT_MS),
        _MAX_TIMEOUT_MS,
    )

    return ScanParams(
        base_url=base_url,
        username=username,
        password=password,
        max_files=max_files,
        include=_parse_include(params),
        timeout_ms=timeout_ms,
        target=_parse_target(params),
    )


def _script_urls(html: bytes) -> list[str]:
    return [
        match.group("src") for match in _SCRIPT_SRC_RE.finditer(html.decode("utf-8", "replace"))
    ]


def _subapp_script_urls(html: bytes, app: str) -> list[str]:
    """Bundles referenced by a sub-application's own entry page."""
    pattern = re.compile(_SUBAPP_SCRIPT_RE.format(app=re.escape(app)), re.IGNORECASE)
    return [match.group("src") for match in pattern.finditer(html.decode("utf-8", "replace"))]


def _registry_routes(menu: object) -> list[dict[str, object]]:
    """Flatten ``install_app_config.menu[].routes[]`` into route details.

    只取一级菜单项自己的 ``routes``，不递归子路由（R11 §1.2 的 menu 口径）。
    """
    if not isinstance(menu, list):
        return []
    found: list[dict[str, object]] = []
    for node in menu:
        if not isinstance(node, dict):
            continue
        entries = node.get("routes")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for key in ("path", "fullPath"):
                value = entry.get(key)
                if not isinstance(value, str) or not value:
                    continue
                detail: dict[str, object] = {"path": value}
                title = entry.get("title")
                if isinstance(title, str) and title:
                    detail["title"] = title
                found.append(detail)
    return found


_CHUNK_MAP_RE = re.compile(
    r'\.u\s*=\s*function\s*\(\s*(\w+)\s*\)\s*\{\s*return\s*"([^"]*)"\s*\+\s*\1'
    r'\s*\+\s*"([^"]*)"\s*\+\s*\{([^{}]*)\}\s*\[\s*\1\s*\]\s*\+\s*"([^"]*)"'
)
_CHUNK_ENTRY_RE = re.compile(r'"?([\w$]+)"?\s*:\s*"([^"]+)"')
_APP_PREFIX_RE = re.compile(r"^(/app/[^/]+/)")


def _app_prefix(url: str) -> str:
    """Return the ``/app/<app>/`` root the given script URL belongs to."""
    match = _APP_PREFIX_RE.match(url)
    return match.group(1) if match else "/"


def chunk_urls(js_text: str, base_prefix: str) -> list[str]:
    """Resolve the lazy-loaded chunk URLs declared by a webpack runtime."""
    found: list[str] = []
    for match in _CHUNK_MAP_RE.finditer(js_text):
        prefix, mid, table, suffix = match.group(2, 3, 4, 5)
        for entry in _CHUNK_ENTRY_RE.finditer(table):
            found.append(f"{base_prefix}{prefix}{entry.group(1)}{mid}{entry.group(2)}{suffix}")
    return list(dict.fromkeys(found))


def _summary_bytes(summary: dict[str, object]) -> int:
    return len(json.dumps(summary, ensure_ascii=False).encode("utf-8"))


def _fit_summary(
    routes: list[object],
    apis: list[object],
    routes_total: int,
    apis_total: int,
    skipped_over_limit: int,
    truncated: bool,
    apps: int,
    registry_error: bool,
    skipped_fetch_error: int = 0,
    platform_error_codes: Sequence[object] = (),
    login_page_error: bool = False,
) -> dict[str, object]:
    """Build the summary, shrinking the detail lists until it fits the byte cap."""
    while True:
        summary: dict[str, object] = {
            "apps": apps,
            "routes": routes_total,
            "apis": apis_total,
            "skipped_over_limit": skipped_over_limit,
            "skipped_fetch_error": skipped_fetch_error,
            "platform_error_codes": list(platform_error_codes),
            "truncated": truncated,
            "registry_error": registry_error,
            "login_page_error": login_page_error,
            "routes_detail": routes,
            "apis_detail": apis,
        }
        if _summary_bytes(summary) <= MAX_SUMMARY_BYTES:
            return summary
        truncated = True
        if not routes and not apis:
            return summary
        if len(routes) >= len(apis):
            del routes[max(1, len(routes) // 2) :]
        else:
            del apis[max(1, len(apis) // 2) :]


def _entry_key(item: object, field: str) -> str:
    """Dedupe key for a route (``path``) or api (``endpoint``) entry."""
    if isinstance(item, dict):
        value = item.get(field)
        if isinstance(value, str):
            return value
    return str(item)


async def scan(
    fetch: Callable[[str], Awaitable[bytes]],
    extract: Callable[[str], tuple[Sequence[object], Sequence[object]]],
    params: ScanParams,
) -> dict[str, object]:
    """Walk the app registry, the sub-app entries and the login bundles."""
    routes: dict[str, object] = {}
    menu_routes: dict[str, object] = {}
    apis: dict[str, object] = {}
    skipped_over_limit = 0
    skipped_fetch_error = 0
    platform_codes: list[object] = []
    apps = 0
    registry_error = False
    script_urls: list[str] = []

    def _note_platform(exc: ScanHttpError) -> None:
        """Count a platform-error response as a missed file and remember its code."""
        nonlocal skipped_fetch_error
        skipped_fetch_error += 1
        code = exc.code
        if code is not None and code not in platform_codes and len(platform_codes) < 5:
            platform_codes.append(code)

    try:
        blob = await fetch(_REGISTRY_PATH)
    except ScanHttpError as exc:
        if exc.kind == "auth":
            raise
        if exc.kind == "platform":
            _note_platform(exc)
        registry = None
    except Exception:  # 注册表不可读时降级：仍扫描 main-app
        registry = None
    else:
        try:
            registry = json.loads(blob.decode("utf-8", "replace"))
        except ValueError:
            registry = None
        del blob

    if isinstance(registry, dict):
        if "menu" in params.include:
            for detail in _registry_routes(registry.get("menu")):
                key = _entry_key(detail, "path")
                menu_routes.setdefault(key, detail)
                routes.setdefault(key, detail)
        register = registry.get("register")
        if isinstance(register, dict):
            apps = len(register)
            for app in register:
                if not isinstance(app, str) or not app:
                    continue
                base = f"/app/{app}/"
                routes.setdefault(base, {"path": base})
                try:
                    entry = await fetch(base)
                except ScanHttpError as exc:
                    if exc.kind == "auth":
                        raise
                    continue
                except Exception:  # 单个子应用入口不可达不影响整体
                    continue
                script_urls.extend(_subapp_script_urls(entry, app))
                del entry
    else:
        registry_error = True

    login_page_error = False
    try:
        html = await fetch(_LOGIN_PATH)
    except ScanHttpError as exc:
        if exc.kind == "auth":
            raise
        # P10-012①：登录页 5xx / 不可解析时按“没抓到”处理，不判失败。
        login_page_error = True
    else:
        script_urls.extend(_script_urls(html))
        del html

    queue: list[str] = list(dict.fromkeys(script_urls))
    queued = set(queue)
    cursor = 0
    slot = _pipeline_slot()

    async def _process_one(
        url: str,
    ) -> tuple[list[object], list[object], list[str], int, int, list[object]]:
        """Fetch, decode and extract one bundle; bytes and text die inside the task."""
        async with slot:
            try:
                data = await fetch(url)
            except ScanHttpError as exc:
                if exc.kind == "auth":
                    raise
                if exc.kind == "too_large":
                    return [], [], [], 1, 0, []
                if exc.kind == "platform":
                    code = exc.code
                    return [], [], [], 0, 1, ([] if code is None else [code])
                return [], [], [], 0, 1, []
            if len(data) > MAX_FILE_BYTES:
                del data
                return [], [], [], 1, 0, []
            text = data.decode("utf-8", "replace")
            del data
            file_routes, file_apis = extract(text)
            chunks = chunk_urls(text, _app_prefix(url))
            del text
            return list(file_routes), list(file_apis), chunks, 0, 0, []

    while cursor < len(queue) and cursor < params.max_files:
        width = min(_SCAN_CONCURRENCY, params.max_files - cursor)
        batch = queue[cursor : cursor + width]
        cursor += len(batch)
        outcomes = await asyncio.gather(
            *(_process_one(url) for url in batch), return_exceptions=True
        )
        # gather 保序：结果仍按队列顺序汇总。
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
            file_routes, file_apis, chunks, over_limit, fetch_errors, codes = outcome
            for item in file_routes:  # M-5：跨文件按 path/endpoint 去重
                routes.setdefault(_entry_key(item, "path"), item)
            for item in file_apis:
                apis.setdefault(_entry_key(item, "endpoint"), item)
            skipped_over_limit += over_limit
            skipped_fetch_error += fetch_errors
            for code in codes:
                if code not in platform_codes and len(platform_codes) < 5:
                    platform_codes.append(code)
            for chunk in chunks:
                if chunk not in queued:
                    queued.add(chunk)
                    queue.append(chunk)

    truncated = cursor < len(queue)

    menu_only = "menu" in params.include and "routes" not in params.include
    if menu_only:
        route_items = list(menu_routes.values())
    else:
        route_items = [] if "routes" not in params.include else list(routes.values())
    api_items = [] if "apis" not in params.include else list(apis.values())
    routes_total = 0 if menu_only else len(route_items)

    return _fit_summary(
        route_items,
        api_items,
        routes_total,
        len(api_items),
        skipped_over_limit,
        truncated,
        apps,
        registry_error,
        skipped_fetch_error=skipped_fetch_error,
        platform_error_codes=platform_codes,
        login_page_error=login_page_error,
    )


_ROUTE_PATH_RE = re.compile(r'\bpath\s*:\s*"([^"]{1,120})"')
_ROUTE_REDIRECT_RE = re.compile(r'\bredirect\s*:\s*"([^"]{1,120})"')
_ROUTE_CONTEXT = ("component", "redirect", "children", "beforeEnter", "lazy")
_REDIRECT_CONTEXT = ("component", "children", "beforeEnter", "lazy", "path")
_ROUTE_CONTEXT_WINDOW = 320

_URL_RE = re.compile(r'\burl\s*:\s*["`]([^"`]{2,120})["`]')
_BASEURL_LITERAL_RE = re.compile(r'\bbaseURL\s*:\s*["`]([^"`]{1,200})["`]')
_BASEURL_IDENT_RE = re.compile(r"\bbaseURL\s*:\s*([A-Za-z_$][\w$]*)")
_METHOD_RE = re.compile(r'\bmethod\s*:\s*["`]([A-Za-z]+)["`]')
_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH"})
_OBJECT_LOOKBEHIND = 3000


def _object_span(js_text: str, index: int) -> tuple[int, int]:
    """Return the span of the object literal enclosing ``index``.

    Walks backwards with a simple brace counter (bounded by
    ``_OBJECT_LOOKBEHIND``), then forwards to the matching close brace. An empty
    span is returned when no enclosing brace is found.
    """
    limit = max(0, index - _OBJECT_LOOKBEHIND)
    depth = 0
    start = -1
    cursor = index - 1
    while cursor >= limit:
        char = js_text[cursor]
        if char == "}":
            depth += 1
        elif char == "{":
            if depth == 0:
                start = cursor
                break
            depth -= 1
        cursor -= 1
    if start < 0:
        return index, index

    depth = 0
    end = len(js_text)
    cursor = start
    while cursor < len(js_text):
        char = js_text[cursor]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = cursor + 1
                break
        cursor += 1
    return start, end


def _resolve_base(owner: str, js_text: str) -> str | None:
    """Find ``baseURL`` in the owning object, resolving identifier assignments."""
    literal = _BASEURL_LITERAL_RE.search(owner)
    if literal is not None:
        return literal.group(1)
    ident = _BASEURL_IDENT_RE.search(owner)
    if ident is None:
        return None
    name = ident.group(1)
    pattern = re.compile(rf'\b{re.escape(name)}\s*=\s*["`]([^"`]{{1,200}})["`]')
    assignment = pattern.search(js_text)
    if assignment is None:
        return None
    return assignment.group(1)


def _normalize_endpoint(value: str) -> str:
    collapsed = re.sub(r"(?<!:)//+", "/", value)
    if not collapsed.startswith("/"):
        collapsed = "/" + collapsed
    stripped = collapsed.rstrip("/")
    return stripped or "/"


def extract_js(js_text: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Extract router entries and API calls from a single JavaScript bundle."""
    routes: dict[str, dict[str, object]] = {}
    for pattern, context in (
        (_ROUTE_PATH_RE, _ROUTE_CONTEXT),
        (_ROUTE_REDIRECT_RE, _REDIRECT_CONTEXT),
    ):
        for match in pattern.finditer(js_text):
            value = match.group(1)
            if " " in value or "." in value:
                continue
            window = js_text[
                max(0, match.start() - _ROUTE_CONTEXT_WINDOW) : match.end() + _ROUTE_CONTEXT_WINDOW
            ]
            if not any(token in window for token in context):
                continue
            routes.setdefault(value, {"path": value})

    apis: dict[str, dict[str, object]] = {}
    for match in _URL_RE.finditer(js_text):
        value = match.group(1)
        if " " in value or value.startswith("http"):
            continue
        start, end = _object_span(js_text, match.start())
        owner = js_text[start:end]
        base = _resolve_base(owner, js_text)
        if base is None:
            continue
        method = ""
        method_match = _METHOD_RE.search(owner)
        if method_match is not None:
            candidate = method_match.group(1).upper()
            if candidate in _METHODS:
                method = candidate
        path = value if value.startswith("/") else "/" + value
        endpoint = _normalize_endpoint(base + path)
        apis.setdefault(endpoint, {"endpoint": endpoint, "method": method})

    return list(routes.values()), list(apis.values())


# --- P10-03d: action handler ------------------------------------------------

_USER_AGENT: Final[str] = "coglink-edge/1.0 (crip_scan)"


def _user_token(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get("user_token")
    if not isinstance(value, str) or not value:
        return None
    return value


def _business_error(payload: object) -> bool:
    """True when the login body carries a non-zero platform ``errorCode``."""
    if not isinstance(payload, dict):
        return False
    code = payload.get("errorCode")
    return isinstance(code, int) and not isinstance(code, bool) and code != 0


def _result(
    task: TaskMessage,
    outcome: TaskOutcome,
    *,
    data: dict[str, object] | None = None,
    error: ErrorObject | None = None,
) -> ResultMessage:
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=outcome,
        data=data,
        error=error,
    )


def _invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"crip_scan 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
    )


def _failed_error(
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


def _unauthorized_error(request_id: str, message: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_AUTH_UNAUTHORIZED,
        message=message,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
    )


def _login_params(params: ScanParams) -> crip_call.CallParams:
    return crip_call.CallParams(
        op="login",
        base_url=params.base_url,
        username=params.username,
        password=params.password,
        timeout_ms=params.timeout_ms,
        target=params.target,
    )


async def _login(client: httpx.AsyncClient, params: ScanParams) -> str:
    """Log in once and return the bare user token; auth failures raise ``auth``."""
    try:
        payload = await crip_call.login(client, _login_params(params), _USER_AGENT)
    except ValueError as exc:  # 非 JSON 回包（网关 401 页面等）
        raise ScanHttpError("auth", "登录响应不可解析") from exc
    if _business_error(payload):
        raise ScanHttpError("auth", "登录被拒绝（errorCode 非 0）")
    token = _user_token(payload)
    if token is None:
        raise ScanHttpError("auth", "登录响应缺少 user_token")
    return token


async def crip_scan_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`crip_scan` 的 handler：登录后遍历脚本包，返回路由/接口摘要。"""
    try:
        params = parse_scan_params(task.params)
    except ScanParamError as exc:
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_invalid_params_error(task.request_id, str(exc)),
        )

    await sink.report("logging-in", None)
    started = time.monotonic()

    try:
        async with crip_call.build_client(params.timeout_ms) as client:
            token = await _login(client, params)

            async def _fetch(path: str) -> bytes:
                """Stream one response, aborting as soon as it passes the size cap."""
                try:
                    async with client.stream(
                        "GET",
                        f"{params.base_url}{path}",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "User-Agent": _USER_AGENT,
                        },
                    ) as response:
                        status = response.status_code
                        if status == 401:
                            raise ScanHttpError("auth", "扫描会话被拒绝（HTTP 401）")
                        buffer = bytearray()
                        async for chunk in response.aiter_bytes():
                            buffer.extend(chunk)
                            if len(buffer) > MAX_FILE_BYTES:
                                raise ScanHttpError("too_large", "单个文件超过大小上限")
                except httpx.TimeoutException as exc:
                    raise ScanHttpError("timeout") from exc
                except httpx.HTTPError as exc:
                    raise ScanHttpError("reachable") from exc

                data = bytes(buffer)
                if status == 200 or status >= 500:
                    code = _body_error_code(_maybe_json(data))
                    if code is not None:
                        if status == 200:
                            if code not in (0, ""):  # 200 却带业务错误码 == 凭据问题
                                raise ScanHttpError(
                                    "auth", f"扫描响应携带 errorCode {code}", code=code
                                )
                        else:  # 平台 5xx：不判失败，按"没抓到"处理
                            raise ScanHttpError("platform", f"平台返回 errorCode {code}", code=code)
                return data

            result = await scan(_fetch, extract_js, params)
    except asyncio.CancelledError:
        raise
    except ScanHttpError as exc:
        if exc.kind == "auth":
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_unauthorized_error(task.request_id, f"crip_scan 登录被拒绝：{exc}"),
            )
        if exc.kind == "timeout":
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_failed_error(
                    task.request_id, "crip_scan 请求超时", details={"timed_out": True}
                ),
            )
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_failed_error(
                task.request_id, "crip_scan 无法连接平台", details={"reachable": False}
            ),
        )

    data: dict[str, object] = {**result}
    data["op"] = "scan"
    data["executed_on"] = "edge"
    data["target_reason"] = "explicit"
    data["duration_ms"] = int((time.monotonic() - started) * 1000)
    return _result(task, TaskOutcome.SUCCEEDED, data=data)
