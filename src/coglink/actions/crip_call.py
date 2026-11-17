"""P10-02: pure parameter validation and request fingerprinting for crip_call.

No I/O in this module: HTTP, ResultMessage wiring and retries land in a later pack.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

import httpx

from coglink.common import sm2

FINGERPRINT_SECRET: Final = "7E#2p9!kLmNqR$sT&vWxYz@2024"

_DEFAULT_TIMEOUT_MS: Final[int] = 30_000
_MAX_TIMEOUT_MS: Final[int] = 120_000
_OPS: Final[frozenset[str]] = frozenset({"login", "call"})
_METHODS: Final[frozenset[str]] = frozenset({"GET"})
_TARGETS: Final[frozenset[str]] = frozenset({"edge", "client"})


def fingerprint(user_agent: str) -> str:
    """HMAC-SHA256 of the User-Agent keyed with the fixed app secret."""
    return hmac.new(
        FINGERPRINT_SECRET.encode(), user_agent.encode(), hashlib.sha256
    ).hexdigest()


class ParamError(ValueError):
    """A crip_call parameter is missing or invalid."""


@dataclass(frozen=True, slots=True)
class CallParams:
    """Validated, normalized parameters for one crip call."""

    op: str
    base_url: str
    username: str
    password: str
    method: str | None = None
    path: str | None = None
    query: dict[str, str] = field(default_factory=dict)
    timeout_ms: int = _DEFAULT_TIMEOUT_MS
    target: str | None = None
    expose_token: bool = False


def _text(params: dict[str, object], name: str) -> str:
    value = params.get(name)
    if value is None:
        raise ParamError(f"{name} 必填")
    if not isinstance(value, str):
        raise ParamError(f"{name} 必须是字符串，收到 {type(value).__name__}")
    return value


def _base_url(params: dict[str, object]) -> str:
    raw = _text(params, "base_url").strip()
    if not raw:
        raise ParamError("base_url 必填，不能为空")
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"}:
        raise ParamError(
            f"base_url 只允许 http/https，收到 scheme={parts.scheme!r}"
        )
    if not parts.hostname:
        raise ParamError(f"base_url 缺少主机名：{raw!r}")
    return raw


def _credential(params: dict[str, object], name: str) -> str:
    value = _text(params, name)
    if not value:
        raise ParamError(f"{name} 必填，不能为空")
    if "\x00" in value:
        raise ParamError(f"{name} 不能包含 NUL 字符")
    return value


def _method(params: dict[str, object]) -> str:
    raw = _text(params, "method")
    method = raw.strip().upper()
    if not method:
        raise ParamError("op=call 时 method 必填，不能为空")
    if method not in _METHODS:
        raise ParamError(f"op=call 时 method 只允许 GET，收到 {raw!r}")
    return method


def _path(params: dict[str, object]) -> str:
    raw = _text(params, "path")
    if not raw:
        raise ParamError("op=call 时 path 必填，不能为空")
    if "://" in raw:
        raise ParamError(f"path 不能是绝对 URL：{raw!r}")
    if raw.startswith("//"):
        raise ParamError(f"path 不能以 '//' 开头：{raw!r}")
    if ".." in raw:
        raise ParamError(f"path 不能包含 '..'，拒绝路径穿越：{raw!r}")
    if not raw.startswith("/"):
        raise ParamError(f"path 必须以 '/' 开头：{raw!r}")
    return raw


def _query(params: dict[str, object]) -> dict[str, str]:
    value = params.get("query")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ParamError(f"query 必须是 dict[str, str]，收到 {type(value).__name__}")
    out: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise ParamError("query 的键和值都必须是字符串")
        out[key] = item
    return out


def _timeout_ms(params: dict[str, object]) -> int:
    value = params.get("timeout_ms")
    if value is None:
        return _DEFAULT_TIMEOUT_MS
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParamError(
            f"timeout_ms 必须是正整数，收到 {type(value).__name__}"
        )
    if value <= 0:
        raise ParamError(f"timeout_ms 必须是正整数，收到 {value}")
    return min(value, _MAX_TIMEOUT_MS)


def _target(params: dict[str, object]) -> str | None:
    value = params.get("target")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParamError(f"target 必须是字符串，收到 {type(value).__name__}")
    if value not in _TARGETS:
        raise ParamError(f"target 只允许 'edge' 或 'client'，收到 {value!r}")
    return value


def _expose_token(params: dict[str, object]) -> bool:
    value = params.get("expose_token")
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ParamError(f"expose_token 必须是 bool，收到 {type(value).__name__}")
    return value


def parse_params(params: dict[str, object]) -> CallParams:
    """Validate ``params`` and normalize them into :class:`CallParams`."""
    if not isinstance(params, dict):
        raise ParamError(f"params 必须是 dict，收到 {type(params).__name__}")

    op = _text(params, "op")
    if op not in _OPS:
        raise ParamError(f"op 只允许 'login' 或 'call'，收到 {op!r}")

    method: str | None = None
    path: str | None = None
    if op == "call":
        method = _method(params)
        path = _path(params)

    return CallParams(
        op=op,
        base_url=_base_url(params),
        username=_credential(params, "username"),
        password=_credential(params, "password"),
        method=method,
        path=path,
        query=_query(params),
        timeout_ms=_timeout_ms(params),
        target=_target(params),
        expose_token=_expose_token(params),
    )


# --- P10-02b: async HTTP layer ---------------------------------------------


class CripHttpError(RuntimeError):
    """A transport-level failure talking to the CRIP gateway.

    ``kind`` is ``"timeout"`` when the request timed out, ``"reachable"`` for
    every other :class:`httpx.HTTPError`.
    """

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


_PUBLIC_KEY_PATH: Final[str] = "/um/get_public_key"
_LOGIN_PATH: Final[str] = "/um/user/login"

_log = logging.getLogger(__name__)


def build_client(timeout_ms: int) -> httpx.AsyncClient:
    """Build a client that always dials direct and never follows redirects."""
    return httpx.AsyncClient(
        timeout=timeout_ms / 1000,
        follow_redirects=False,
        trust_env=False,
    )


def _log_request(method: str, path: str, status: int, duration_ms: int) -> None:
    """Log whitelisted fields only: never headers, bodies or credentials."""
    _log.debug("crip_call %s %s -> %s in %dms", method, path, status, duration_ms)


async def _request(
    client: httpx.AsyncClient,
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> tuple[httpx.Response, int]:
    started = time.monotonic()
    try:
        response = await client.request(
            method,
            f"{base_url}{path}",
            headers=headers,
            json=json_body,
            params=query,
        )
    except httpx.TimeoutException as exc:
        raise CripHttpError("timeout") from exc
    except httpx.HTTPError as exc:
        raise CripHttpError("reachable") from exc

    duration_ms = int((time.monotonic() - started) * 1000)
    _log_request(method, path, response.status_code, duration_ms)
    return response, duration_ms


async def fetch_public_key(
    client: httpx.AsyncClient, params: CallParams, user_agent: str
) -> str:
    """GET the gateway public key, carrying the UA fingerprint."""
    response, _ = await _request(
        client,
        params.base_url,
        "GET",
        _PUBLIC_KEY_PATH,
        headers={"X-Fingerprint": fingerprint(user_agent)},
    )
    payload: dict[str, object] = response.json()
    return str(payload["public_key"])


async def login(
    client: httpx.AsyncClient, params: CallParams, user_agent: str
) -> dict[str, object]:
    """Fetch the public key, then POST the SM2-encrypted credentials."""
    public_key = await fetch_public_key(client, params, user_agent)
    response, _ = await _request(
        client,
        params.base_url,
        "POST",
        _LOGIN_PATH,
        json_body={
            "username": params.username,
            "password": sm2.sm2_encrypt_b64(public_key, params.password),
        },
    )
    payload: dict[str, object] = response.json()
    return payload


async def call_api(
    client: httpx.AsyncClient, params: CallParams, token: str
) -> dict[str, object]:
    """GET one business path with the bearer token and describe the response."""
    response, duration_ms = await _request(
        client,
        params.base_url,
        "GET",
        params.path or "",
        headers={"Authorization": f"Bearer {token}"},
        query=params.query or None,
    )
    return {
        "status": response.status_code,
        "headers": dict(response.headers),
        "body": response.text,
        "duration_ms": duration_ms,
    }
