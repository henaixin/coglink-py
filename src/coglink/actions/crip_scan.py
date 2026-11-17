"""Scanning skeleton for the ``crip_scan`` action (P10-03a).

Pure logic only: the network fetch and the per-file extraction are injected, so
this module never touches HTTP and never pulls in the result-message layer.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_FILES = 300
MAX_MAX_FILES = 600
MAX_SUMMARY_BYTES = 200 * 1024

_LOGIN_PATH = "/app/main-app/user/login"
_SCRIPT_SRC_RE = re.compile(
    r"""<script\b[^>]*\bsrc\s*=\s*["'](?P<src>/app/main-app/[^"']+\.js)["']""",
    re.IGNORECASE,
)
_ALLOWED_INCLUDE = frozenset({"menu", "routes", "apis"})
_ALLOWED_TARGET = frozenset({"edge", "client"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_DEFAULT_TIMEOUT_MS = 30_000
_MAX_TIMEOUT_MS = 120_000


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
    """Transport-level failure; ``kind`` is ``timeout``, ``reachable`` or ``auth``."""

    def __init__(self, kind: str, message: str | None = None) -> None:
        super().__init__(message or kind)
        self.kind = kind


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


def _summary_bytes(summary: dict[str, object]) -> int:
    return len(json.dumps(summary, ensure_ascii=False).encode("utf-8"))


def _fit_summary(
    routes: list[object],
    apis: list[object],
    routes_total: int,
    apis_total: int,
    skipped_over_limit: int,
    truncated: bool,
) -> dict[str, object]:
    """Build the summary, shrinking the detail lists until it fits the byte cap."""
    while True:
        summary: dict[str, object] = {
            "apps": 0,
            "routes": routes_total,
            "apis": apis_total,
            "skipped_over_limit": skipped_over_limit,
            "truncated": truncated,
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


async def scan(
    fetch: Callable[[str], Awaitable[bytes]],
    extract: Callable[[str], tuple[list[object], list[object]]],
    params: ScanParams,
) -> dict[str, object]:
    """Fetch the login page, walk its bundles and merge the extracted inventory."""
    html = await fetch(_LOGIN_PATH)
    script_urls = _script_urls(html)
    del html

    truncated = len(script_urls) > params.max_files

    routes: list[object] = []
    apis: list[object] = []
    skipped_over_limit = 0

    for url in script_urls[: params.max_files]:
        data = await fetch(url)
        if len(data) > MAX_FILE_BYTES:
            skipped_over_limit += 1
            del data
            continue
        text = data.decode("utf-8", "replace")
        del data
        file_routes, file_apis = extract(text)
        del text
        routes.extend(file_routes)
        apis.extend(file_apis)

    return _fit_summary(
        routes,
        apis,
        len(routes),
        len(apis),
        skipped_over_limit,
        truncated,
    )


_ROUTE_PATH_RE = re.compile(r'\bpath\s*:\s*"([^"]{1,120})"')
_ROUTE_CONTEXT = ("component", "redirect", "children", "beforeEnter", "lazy")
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
    for match in _ROUTE_PATH_RE.finditer(js_text):
        value = match.group(1)
        if " " in value or "." in value:
            continue
        window = js_text[
            max(0, match.start() - _ROUTE_CONTEXT_WINDOW) : match.end() + _ROUTE_CONTEXT_WINDOW
        ]
        if not any(token in window for token in _ROUTE_CONTEXT):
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
