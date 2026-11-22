"""P10-02: pure parameter validation and request fingerprinting for crip_call.

No I/O in this module: HTTP, ResultMessage wiring and retries land in a later pack.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

import httpx

from coglink.actions import confirmation
from coglink.common import sm2
from coglink.common.redact import redact_text
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

if TYPE_CHECKING:
    from coglink.edge.runner import ProgressSink

FINGERPRINT_SECRET: Final = "7E#2p9!kLmNqR$sT&vWxYz@2024"

_DEFAULT_TIMEOUT_MS: Final[int] = 30_000
_MAX_TIMEOUT_MS: Final[int] = 120_000
_OPS: Final[frozenset[str]] = frozenset({"login", "call", "threshold", "batch"})
# §1.1：批量只允许 R0/R1 的两类 item；R2 必须单条两阶段。
_BATCH_OPS: Final[frozenset[str]] = frozenset({"call", "threshold"})
_MAX_BATCH_ITEMS: Final[int] = 20
_BATCH_MESSAGE_LIMIT: Final[int] = 200
# P13-007：逐条 before/after 的字节上限，超过则摘要化为 preview。
_BATCH_VALUE_LIMIT: Final[int] = 512
# item 未显式给出时，从批次顶层继承的连接参数。
_BATCH_INHERIT: Final[tuple[str, ...]] = (
    "base_url",
    "username",
    "password",
    "query",
    "timeout_ms",
    "target",
    "expose_token",
)
_METHODS: Final[frozenset[str]] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_TARGETS: Final[frozenset[str]] = frozenset({"edge", "client"})
# C-06：只读 POST 白名单，逐条列举实测属查询的路径；后缀通配会误放行写入。
# `/urp/callback/test`（以及任何 /test）会真实发包，绝不收录。
_READONLY_POST_PATHS: Final[frozenset[str]] = frozenset(
    {
        "/cb/log/search",
        "/cb/log/list",
        "/usm/camera/list",
        "/usm/v1/camera/list",
        "/usm/camera/check_cameras_exists",
        # 注意：`/vam/stream/jobs` **不能**放进只读白名单——同一个路径
        # `POST` 是"建任务"（真实写操作），会因此被判 R0 而跳过确认（2026-11-22 实测到）。
        # 它的"列表"语义只体现在 `GET`，不需要白名单。
        "/vam/stream/job/allocations/list",
        "/am/algorithm/library/list",
        "/am/algorithm/installed/list",
        "/am/app/installed/list",
    }
)

# §1.3 判定表第 2/3 行：命中即 R2 的路径片段。
_R2_MARKERS: Final[tuple[str, ...]] = (
    "/delete",
    "/remove",
    "/purge",
    "/batch",
    "/install",
    "/package",
    "/publish",
    "/job/run",
    "/start",
    "/stop",
)
_RISK_ORDER: Final[dict[str, int]] = {"R0": 0, "R1": 1, "R2": 2}
# fields.md 第一节：写入接口 → (列表接口, 主键字段)；未收录的写路径不读原值。
_WRITE_LIST_PATHS: Final[dict[str, tuple[str, str]]] = {
    # C-03：改用实测可用列表接口（旧路径多数返回 500）。
    "/usm/camera/add": ("/usm/camera/list", "camera_id"),
    "/usm/camera/change": ("/usm/camera/list", "camera_id"),
    "/usm/camera/deletes": ("/usm/camera/list", "camera_id"),
    "/vam/stream/job/run": ("/vam/stream/jobs", "job_id"),
    "/vam/stream/jobs": ("/vam/stream/jobs", "job_id"),
    "/am/algorithm/publish/action": ("/am/algorithm/installed/list", "algorithm_uuid"),
}

# C-02：纯动作型写接口没有回读语义（run/stop/start/test 等），不判定验证结果。
_ACTION_WRITE_MARKERS: Final[tuple[str, ...]] = ("/run", "/stop", "/start", "/test")


def _is_action_write(path: str) -> bool:
    return any(marker in path for marker in _ACTION_WRITE_MARKERS)


# E-05：服务端会改写的字段，命中时不参与回读比对，避免产出假 False。
_SERVER_OVERRIDE_FIELDS: Final[frozenset[str]] = frozenset({"push_alarm_video_clip"})

# fields.md 里标注「待现场确认」的字段名（P11-031）。
# C-05：写接口实测字段是复数 `camera_types`；同时保留单数避免漏保护。
UNVERIFIED_FIELDS: Final[frozenset[str]] = frozenset(
    {"camera_type", "camera_types", "confidence"}
)
# 写失败 details 中按关键字过滤的敏感键（不区分大小写），P11-004。
_SECRET_KEYS: Final[frozenset[str]] = frozenset({"password", "token", "authorization"})
# 平台 body errorCode → 协议码（§1.3「5xx 语义」）；未收录一律 E_INTERNAL。
_BODY_CODE_MAP: Final[dict[int, ErrorCode]] = {
    40001: ErrorCode.E_INVALID_PARAMS,
    40101: ErrorCode.E_AUTH_UNAUTHORIZED,
    40301: ErrorCode.E_AUTH_FORBIDDEN,
    40401: ErrorCode.E_NOT_FOUND,
    40901: ErrorCode.E_CONFLICT,
    42901: ErrorCode.E_RATE_LIMITED,
    50001: ErrorCode.E_INTERNAL,
    # C-04：现场实测平台业务码。
    210032010: ErrorCode.E_CONFLICT,  # 重复的流地址
    210014008: ErrorCode.E_NOT_FOUND,  # 接口路由不存在
    210014001: ErrorCode.E_INTERNAL,  # 服务器错误
    210050021: ErrorCode.E_INTERNAL,  # 手动分组为空
    # R15：交叉验证报告补录。
    210050004: ErrorCode.E_NOT_FOUND,  # 节点不存在
    210014004: ErrorCode.E_INVALID_PARAMS,  # 参数错误
}

# C-04：已知码的中文说明；未知码在 _write_failure 里原样保留码值 + errorMsg。
_BODY_CODE_MESSAGES: Final[dict[int, str]] = {
    210032010: "重复的流地址",
    210014008: "接口路由不存在",
    210014001: "服务器错误",
    210050021: "手动分组为空",
    210050004: "节点不存在",
    210014004: "参数错误",
}


def classify_risk(method: str, path: str) -> str:
    """§1.3 档位判定：自上而下命中即止，无法判定一律 R2。"""
    normalized = method.strip().upper() if isinstance(method, str) else ""
    if normalized == "GET":
        return "R0"
    if normalized == "POST" and path in _READONLY_POST_PATHS:
        return "R0"
    if normalized == "DELETE" or any(marker in path for marker in _R2_MARKERS):
        return "R2"
    if not path:
        return "R2"
    if normalized in {"POST", "PUT", "PATCH"}:
        return "R1"
    return "R2"


def fingerprint(user_agent: str) -> str:
    """HMAC-SHA256 of the User-Agent keyed with the fixed app secret."""
    return hmac.new(FINGERPRINT_SECRET.encode(), user_agent.encode(), hashlib.sha256).hexdigest()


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
    body: dict[str, object] = field(default_factory=dict)
    risk: str = "R0"
    confirmed: bool = False
    confirm_token: str | None = None
    before: object | None = None
    acknowledge_unverified: bool = False
    job_id: str | None = None
    algorithm_id: int | str | None = None
    patches: list[dict[str, object]] = field(default_factory=list)
    items: list[CallParams] = field(default_factory=list)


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
        raise ParamError(f"base_url 只允许 http/https，收到 scheme={parts.scheme!r}")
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
        allowed = "/".join(sorted(_METHODS))
        raise ParamError(f"op=call 时 method 只允许 {allowed}，收到 {raw!r}")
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
        raise ParamError(f"timeout_ms 必须是正整数，收到 {type(value).__name__}")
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


def _acknowledge_unverified(params: dict[str, object]) -> bool:
    value = params.get("acknowledge_unverified")
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ParamError(f"acknowledge_unverified 必须是 bool，收到 {type(value).__name__}")
    return value


def _body(params: dict[str, object]) -> dict[str, object]:
    value = params.get("body")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ParamError(f"body 必须是 dict，收到 {type(value).__name__}")
    return dict(value)


def _risk(params: dict[str, object], method: str, path: str) -> str:
    """§1.3：入参 risk 只允许提升档位，等于或更高时采用。"""
    computed = classify_risk(method, path)
    raw = params.get("risk")
    if raw is None:
        return computed
    if not isinstance(raw, str) or raw not in {"R1", "R2"}:
        raise ParamError(f"risk 只允许 'R1' 或 'R2'（只许提升），收到 {raw!r}")
    if _RISK_ORDER[raw] < _RISK_ORDER[computed]:
        raise ParamError(f"risk={raw} 低于判定档位 {computed}，只允许提升")
    return raw


def _confirmed(params: dict[str, object]) -> bool:
    value = params.get("confirmed")
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ParamError(f"confirmed 必须是 bool，收到 {type(value).__name__}")
    return value


def _confirm_token(params: dict[str, object]) -> str | None:
    value = params.get("confirm_token")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ParamError("confirm_token 必须是非空字符串")
    return value


def _before(params: dict[str, object]) -> object | None:
    """调用方提供的原值（对象或 JSON 字符串），不进 ``params_core``。"""
    return params.get("before")


def _threshold_text(params: dict[str, object], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ParamError(f"op=threshold 的 {name} 必填且必须是非空字符串")
    return value


def _algorithm_id(params: dict[str, object]) -> int | str:
    value = params.get("algorithm_id")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ParamError("op=threshold 的 algorithm_id 必填（整数或非空字符串）")
    if isinstance(value, str) and not value.strip():
        raise ParamError("op=threshold 的 algorithm_id 必填（整数或非空字符串）")
    return value


def _patches(params: dict[str, object]) -> list[dict[str, object]]:
    value = params.get("patches")
    if not isinstance(value, list) or not value:
        raise ParamError("op=threshold 的 patches 必须是非空数组")
    patches: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ParamError("patches 的每一项都必须是 {name, vals} 对象")
        name = item.get("name")
        vals = item.get("vals")
        if not isinstance(name, str) or not name:
            raise ParamError("patches 的 name 必须是非空字符串")
        if not isinstance(vals, list):
            raise ParamError(f"patches[{name}].vals 必须是数组")
        patches.append({"name": name, "vals": list(vals)})
    return patches


def _batch_items(params: dict[str, object], target: str | None) -> list[CallParams]:
    """校验 items 并复用单条 ``parse_params``；任何 R2 在发请求前整批拒绝。"""
    raw = params.get("items")
    if not isinstance(raw, list):
        raise ParamError("op=batch 的 items 必须是数组")
    if not 1 <= len(raw) <= _MAX_BATCH_ITEMS:
        raise ParamError(f"op=batch 的 items 必须是 1..{_MAX_BATCH_ITEMS} 条，收到 {len(raw)} 条")

    items: list[CallParams] = []
    for index, entry in enumerate(raw):
        number = index + 1
        if not isinstance(entry, dict):
            raise ParamError(f"批量第 {number} 条 item 必须是对象")
        # §1.1 写安全：整批同一 target，item 内不得再指定。
        if "target" in entry:
            raise ParamError(f"批量第 {number} 条 item 不允许 target（整批同端执行）")
        if entry.get("op") not in _BATCH_OPS:
            raise ParamError(f"批量第 {number} 条 item 的 op 只允许 call 或 threshold")
        merged = dict(entry)
        for name in _BATCH_INHERIT:
            value = params.get(name)
            if name not in merged and value is not None:
                merged[name] = value
        # 整批一次确认，条目不再各自要求 confirmed。
        merged["confirmed"] = True
        try:
            item = parse_params(merged)
        except ParamError as exc:
            raise ParamError(f"批量第 {number} 条 item：{exc}") from exc
        if item.risk == "R2":
            raise ParamError(
                f"批量不允许 R2：第 {number} 条（{item.method} {item.path}）必须单条执行"
            )
        # P13-016：与单条 R1 相同的未验证字段检查，ack 只看 item 自身。
        unverified = _unverified_fields(item)
        if item.method not in (None, "GET") and unverified and not item.acknowledge_unverified:
            raise ParamError(
                f"批量第 {number} 条 item 含未验证字段，需要 item 级 "
                f"acknowledge_unverified=true：{', '.join(unverified)}"
            )
        items.append(item)
    return items


def parse_params(params: dict[str, object]) -> CallParams:
    """Validate ``params`` and normalize them into :class:`CallParams`."""
    if not isinstance(params, dict):
        raise ParamError(f"params 必须是 dict，收到 {type(params).__name__}")

    op = _text(params, "op")
    if op not in _OPS:
        raise ParamError(f"op 只允许 'login'/'call'/'threshold'/'batch'，收到 {op!r}")

    method: str | None = None
    path: str | None = None
    body: dict[str, object] = {}
    risk = "R0"
    confirmed = False
    confirm_token: str | None = None
    acknowledge_unverified = False
    target = _target(params)
    if op == "batch":
        if not _confirmed(params):
            raise ParamError("op=batch 需要确认：必须显式带 confirmed=true")
        return CallParams(
            op=op,
            base_url=_base_url(params),
            username=_credential(params, "username"),
            password=_credential(params, "password"),
            query=_query(params),
            timeout_ms=_timeout_ms(params),
            target=target,
            expose_token=_expose_token(params),
            confirmed=True,
            items=_batch_items(params, target),
        )
    if op == "threshold":
        job_id = _threshold_text(params, "job_id")
        algorithm_id = _algorithm_id(params)
        patches = _patches(params)
        if target is None:
            raise ParamError("op=threshold 写操作必须显式 target（'edge' 或 'client'）")
        confirmed = _confirmed(params)
        if not confirmed:
            raise ParamError("R1 需要确认：写操作必须显式带 confirmed=true")
        return CallParams(
            op=op,
            base_url=_base_url(params),
            username=_credential(params, "username"),
            password=_credential(params, "password"),
            query=_query(params),
            timeout_ms=_timeout_ms(params),
            target=target,
            expose_token=_expose_token(params),
            risk="R1",
            confirmed=confirmed,
            before=_before(params),
            job_id=job_id,
            algorithm_id=algorithm_id,
            patches=patches,
        )
    if op == "call":
        method = _method(params)
        path = _path(params)
        body = _body(params)
        if method != "GET" and target is None:
            raise ParamError(f"写操作（method={method}）必须显式 target（'edge' 或 'client'）")
        risk = _risk(params, method, path)
        confirmed = _confirmed(params)
        confirm_token = _confirm_token(params)
        if risk != "R2" and confirm_token is not None:
            raise ParamError(
                "confirm_token 只允许用于 R2 二次确认；未验证字段需要 acknowledge_unverified=true"
            )
        acknowledge_unverified = _acknowledge_unverified(params)
        if risk == "R1" and not confirmed:
            raise ParamError("R1 需要确认：写操作必须显式带 confirmed=true")

    return CallParams(
        op=op,
        base_url=_base_url(params),
        username=_credential(params, "username"),
        password=_credential(params, "password"),
        method=method,
        path=path,
        query=_query(params),
        timeout_ms=_timeout_ms(params),
        target=target,
        expose_token=_expose_token(params),
        body=body,
        risk=risk,
        confirmed=confirmed,
        confirm_token=confirm_token,
        before=_before(params),
        acknowledge_unverified=acknowledge_unverified,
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

_LOGIN_TTL_DEFAULT: Final[float] = 600.0

# (base_url, username) → (login payload, monotonic 到期时刻)。仅进程内共享，不落盘。
_login_cache: dict[tuple[str, str], tuple[dict[str, object], float]] = {}


def _login_cache_key(params: CallParams) -> tuple[str, str]:
    return (params.base_url.rstrip("/"), params.username)


def _login_ttl(payload: dict[str, object]) -> float:
    """平台返回的过期信息优先，缺失时用 10 分钟兜底。"""
    for key in ("expires_in", "expire_in", "expiresIn", "token_expire"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            if value > 1_000_000_000:  # 绝对时间戳（秒）而非秒数
                return max(0.0, float(value) - time.time())
            return float(value)
    return _LOGIN_TTL_DEFAULT


def _login_cache_get(params: CallParams) -> dict[str, object] | None:
    key = _login_cache_key(params)
    entry = _login_cache.get(key)
    if entry is None:
        return None
    payload, expires_at = entry
    if time.monotonic() >= expires_at:
        _login_cache.pop(key, None)
        return None
    return payload


def _login_cache_put(params: CallParams, payload: dict[str, object]) -> None:
    _login_cache[_login_cache_key(params)] = (payload, time.monotonic() + _login_ttl(payload))


def _login_cache_drop(params: CallParams) -> None:
    _login_cache.pop(_login_cache_key(params), None)


def _store_login_response(params: CallParams, response: httpx.Response) -> None:
    if response.status_code != 200:
        return
    try:
        payload = response.json()
    except ValueError:
        return
    if isinstance(payload, dict) and not _business_error(payload) and _user_token(payload):
        _login_cache_put(params, payload)


async def _login_cached(
    client: httpx.AsyncClient, params: CallParams, user_agent: str, *, force: bool = False
) -> httpx.Response:
    """登录响应：进程内命中则复用过，缺失/过期时只重新登录一次。"""
    if not force:
        cached = _login_cache_get(params)
        if cached is not None:
            return httpx.Response(200, json=cached)
    response = await _login_exchange(client, params, user_agent)
    _store_login_response(params, response)
    return response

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
    json_body: dict[str, object] | None = None,
    query: dict[str, str] | None = None,
) -> tuple[httpx.Response, int]:
    started = time.monotonic()
    try:
        response = await client.request(
            method,
            f"{base_url}{path}",
            headers={"User-Agent": _USER_AGENT, **(headers or {})},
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


async def fetch_public_key(client: httpx.AsyncClient, params: CallParams, user_agent: str) -> str:
    """GET the gateway public key, carrying the UA fingerprint."""
    response, _ = await _request(
        client,
        params.base_url,
        "GET",
        _PUBLIC_KEY_PATH,
        headers={
            "X-Fingerprint": fingerprint(user_agent),
            "User-Agent": user_agent,
        },
    )
    payload: dict[str, object] = response.json()
    return str(payload["public_key"])


async def _login_exchange(
    client: httpx.AsyncClient, params: CallParams, user_agent: str
) -> httpx.Response:
    """Fetch the public key, then POST the SM2-encrypted credentials.

    Kept separate from :func:`login` so the handler can inspect the status code.
    """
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
    return response


async def login(
    client: httpx.AsyncClient, params: CallParams, user_agent: str
) -> dict[str, object]:
    """Fetch the public key, then POST the SM2-encrypted credentials."""
    payload: dict[str, object] = (await _login_exchange(client, params, user_agent)).json()
    return payload


async def call_api(client: httpx.AsyncClient, params: CallParams, token: str) -> dict[str, object]:
    """Issue one business request with the bearer token and describe the response."""
    response, duration_ms = await _request(
        client,
        params.base_url,
        params.method or "GET",
        params.path or "",
        headers={"Authorization": f"Bearer {token}"},
        json_body=params.body or None,
        query=params.query or None,
    )
    return {
        "status": response.status_code,
        "headers": dict(response.headers),
        "body": response.text,
        "duration_ms": duration_ms,
    }


def _read_target(path: str) -> tuple[str, str | None]:
    """Write path → (list path, primary key); empty list path means no read."""
    entry = _WRITE_LIST_PATHS.get(path)
    if entry is None:
        return "", None
    return entry


def _list_entries(payload: object) -> list[dict[str, object]]:
    """Extract record rows from a list response, tolerating the usual wrappers."""
    rows: object = payload if isinstance(payload, list) else None
    if rows is None and isinstance(payload, dict):
        for key in ("data", "items", "list", "rows", "records"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                rows = candidate
                break
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


async def _read_value(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    path: str,
    key: str | None = None,
    wanted: object | None = None,
) -> tuple[object, str, dict[str, object]]:
    """GET before/after；成功时来源记为路径，取不到时记为 ``unavailable``。"""
    response, _ = await _request(
        client,
        params.base_url,
        "GET",
        path,
        headers={"Authorization": f"Bearer {token}"},
        # C-08：读路径只带读取需要的分页键，不复用写请求的 query。
        query={"page_size": "200"},
    )
    if response.status_code >= 400:
        return None, "unavailable", {"path": path, "reason": f"http_{response.status_code}"}
    try:
        payload: object = response.json()
    except ValueError:
        return response.text, path, {"path": path}
    if key is None:
        return payload, path, {"path": path}
    if wanted is None:
        wanted = params.body.get(key)
    if wanted is None:
        return None, "unavailable", {"path": path, "reason": "missing_key"}
    for row in _list_entries(payload):
        if row.get(key) == wanted:
            return row, path, {"path": path}
    return None, "unavailable", {"path": path, "reason": "not_found"}


def _server_overridden(body: dict[str, object], after: object) -> list[str]:
    """E-05：列出被服务端改写、因而不参与比对的字段。"""
    if not isinstance(after, dict):
        return sorted(key for key in body if key in _SERVER_OVERRIDE_FIELDS)
    return sorted(
        key
        for key in body
        if key in _SERVER_OVERRIDE_FIELDS and after.get(key) != body[key]
    )


def _verify(after: object, body: dict[str, object], *, readable: bool = True) -> bool | None:
    """三态：True 回读一致 / False 回读不一致 / None 无回读语义。"""
    if not readable:
        return None
    if not body or not isinstance(after, dict):
        return False
    compared = {k: v for k, v in body.items() if k not in _SERVER_OVERRIDE_FIELDS}
    return all(after.get(key) == value for key, value in compared.items())


def _before_fields(
    before: object, source: str, detail: dict[str, object] | None
) -> dict[str, object]:
    fields: dict[str, object] = {"before": before, "before_source": source}
    if source == "unavailable" and detail is not None:
        fields["before_source_detail"] = detail
    return fields


def _primary_key(body: dict[str, object], payload: object, key: str | None) -> object | None:
    """E-02：回读主键优先请求体，缺失回落响应体（顶层 / data / data.data）。"""
    if key is None:
        return None
    wanted = body.get(key)
    if wanted is not None:
        return wanted
    node: object = payload
    for _ in range(3):
        if not isinstance(node, dict):
            return None
        if key in node:
            value: object = node[key]
            return value
        node = node.get("data")
    return None


async def _read_after(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    list_path: str,
    key: str | None,
    outcome: dict[str, object],
) -> tuple[object, str, dict[str, object], object | None]:
    """写后回读：动作型不读；未收录路径仍回读写路径供人工核对。"""
    if _is_action_write(params.path or ""):
        return None, "unavailable", {}, None
    read_path = list_path or (params.path or "")
    if not read_path:
        return None, "unavailable", {}, None
    if not list_path:
        after, source, detail = await _read_value(client, params, token, read_path)
        return after, source, detail, None
    primary = _primary_key(params.body, _json_payload(outcome.get("body")), key)
    if primary is None:
        return None, "unavailable", {"path": list_path, "reason": "no_primary_key"}, None
    after, source, detail = await _read_value(
        client, params, token, list_path, key, wanted=primary
    )
    return after, source, detail, primary


def _verify_verdict(
    path: str | None,
    list_path: str,
    key: str | None,
    primary: object | None,
    after: object,
    after_source: str,
    after_detail: dict[str, object],
    body: dict[str, object],
) -> dict[str, object]:
    """E-03：verified 保持三态，但 null 必须带可操作 reason。"""
    if _is_action_write(path or ""):
        return {"verified": None, "verify_reason": "no_readback_semantics"}
    if not list_path:
        fields: dict[str, object] = {
            "verified": None,
            "verify_reason": "no_readback_path",
            "verify_hint": "该写路径未收录回读接口，必须人工核对写入结果",
        }
        overridden = _server_overridden(body, after)
        if overridden:
            fields["server_overridden"] = overridden
        return fields
    if key is not None and primary is None:
        return {
            "verified": None,
            "verify_reason": "no_primary_key",
            "verify_hint": "请求体与响应体都没有主键，请按名称/流地址二次确认",
        }
    if after_source == "unavailable":
        reason = str(after_detail.get("reason", ""))
        if reason == "not_found":
            return {"verified": False}
        if reason == "missing_key":
            return {"verified": None, "verify_reason": "missing_key"}
        return {
            "verified": None,
            "verify_reason": "unreachable",
            "verify_detail": after_detail,
        }
    result: dict[str, object] = {"verified": _verify(after, body)}
    overridden = _server_overridden(body, after)
    if overridden:
        result["server_overridden"] = overridden
    return result


# --- P10-03: action handler ------------------------------------------------

_USER_AGENT: Final[str] = "coglink-edge/1.0 (crip_call)"


def _invalid_params_error(request_id: str, detail: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INVALID_PARAMS,
        message=f"crip_call 参数非法：{detail}",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
    )


def _task_failed_error(
    request_id: str,
    message: str,
    *,
    details: dict[str, object],
    code: ErrorCode = ErrorCode.E_TASK_FAILED,
) -> ErrorObject:
    return ErrorObject(
        code=code,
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


def _business_error(payload: object) -> bool:
    """True when the login body carries a non-zero platform ``errorCode``.

    R18-B1：平台真实失败回包把码放在 ``data.errorCode``（实测 400 +
    ``{"data":{"errorCode":210020030,...}}``），只看顶层会漏判成登录成功。
    """
    code = _body_error_code(payload)
    return code is not None and code != 0


def _login_rejected(
    task: TaskMessage,
    op: str,
    *,
    status: int,
    raw_code: int | None,
    error_msg: str | None,
    missing_token: bool = False,
) -> ResultMessage:
    """R18-B1：登录失败统一收口（HTTP 非 200 / 业务码非 0 / 无 token）。"""
    details: dict[str, object] = {"status": status}
    if raw_code is not None:
        details["error_code"] = raw_code
    if error_msg:
        details["error_msg"] = error_msg
    if missing_token:
        message = "crip_call 登录响应缺少 user_token"
    elif raw_code is not None:
        message = f"crip_call 登录被拒绝（平台错误码 {raw_code}"
        if error_msg:
            message += f"：{error_msg}"
        message += "）"
    else:
        message = f"crip_call 登录被拒绝（HTTP {status}）"
    return _result(
        task,
        TaskOutcome.FAILED,
        data=_unauthenticated_data(op),
        error=ErrorObject(
            code=ErrorCode.E_AUTH_UNAUTHORIZED,
            message=message,
            retryable=False,
            source=ErrorSource.EDGE_AGENT,
            request_id=task.request_id,
            details=details,
        ),
    )


def _user_token(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get("user_token")
    if not isinstance(value, str) or not value:
        return None
    return value


def _login_data(
    payload: dict[str, object], *, expose_token: bool, token: str | None
) -> dict[str, object]:
    """Business fields of the login body; credentials never leave the handler."""
    data = {key: value for key, value in payload.items() if key not in {"user_token", "token"}}
    if expose_token and token is not None:
        data["token"] = token
    return data


def _base_data(op: str) -> dict[str, object]:
    return {
        "op": op,
        "authenticated": True,
        # 本轮固定在 edge 执行；下一包接 target 选择后再填真实值。
        "executed_on": "edge",
        "target_reason": "explicit",
    }


def _unauthenticated_data(op: str) -> dict[str, object]:
    """D-02：登录业务失败必须让调用方看到 authenticated=false。"""
    return {
        "op": op,
        "authenticated": False,
        "executed_on": "edge",
        "target_reason": "explicit",
    }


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


def _call_data(params: CallParams, outcome: dict[str, object]) -> dict[str, object]:
    data = _base_data(params.op)
    data.update(
        {
            "status": outcome["status"],
            "headers": outcome["headers"],
            "body": outcome["body"],
            "body_truncated": bool(outcome.get("body_truncated", False)),
            "duration_ms": outcome["duration_ms"],
            "risk_level": params.risk,
        }
    )
    return data


async def _write_r1(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
) -> ResultMessage:
    """R1：一次调用内读原值 → 写 → 回读（§1.3）。"""
    list_path, key = _read_target(params.path or "")
    if list_path:
        await sink.report("reading-before", None)
        before, before_source, before_detail = await _read_value(
            client, params, token, list_path, key
        )
    else:
        # 无列表接口：不读原值，采用调用方提供的 before（P11-034）。
        before, before_source, before_detail = _before_value(
            params, (None, "unavailable", {"path": params.path, "reason": "no_reader"})
        )
    await sink.report("writing", None)
    outcome = await call_api(client, params, token)
    status_value = outcome["status"]
    if isinstance(status_value, int) and status_value >= 400:
        return _write_failure(task, params, token, outcome)
    await sink.report("reading-after", None)
    after, after_source, after_detail, primary = await _read_after(
        client, params, token, list_path, key, outcome
    )

    data = _call_data(params, outcome)
    data.update(_before_fields(before, before_source, before_detail))
    data.update(
        {
            "after": after,
            "unverified_fields": _unverified_fields(params),
        }
    )
    data.update(
        _verify_verdict(
            params.path,
            list_path,
            key,
            primary,
            after,
            after_source,
            after_detail,
            params.body,
        )
    )
    return _result(task, TaskOutcome.SUCCEEDED, data=data)


_CONFIRM_FAILURE: Final[dict[str, str]] = {
    "signature": "R2 需要确认：确认无效（签名不符）",
    "params": "确认无效",
    "expired": "确认已过期",
    "replayed": "确认已使用",
}


def _params_core(params: CallParams) -> dict[str, object]:
    """§1.3：token 只绑定用户输入；before/impact 随状态变化，不进 token。"""
    return {
        "method": params.method,
        "path": params.path,
        "body": params.body,
        "risk": params.risk,
        "target": params.target,
    }


def _json_payload(text: object) -> object:
    """Parse a response body, returning ``None`` when it is not JSON."""
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _body_error_code(payload: object) -> int | None:
    """Read ``errorCode`` from the body top level or ``data.errorCode``."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("errorCode")
    if raw is None:
        data = payload.get("data")
        if isinstance(data, dict):
            raw = data.get("errorCode")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _body_error_msg(payload: object) -> str | None:
    """Read ``errorMsg``/``message`` from the body top level or ``data``."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("errorMsg") or payload.get("message")
    if raw is None:
        data = payload.get("data")
        if isinstance(data, dict):
            raw = data.get("errorMsg") or data.get("message")
    if isinstance(raw, str) and raw:
        return raw
    return None


_SECRET_TEXT = re.compile(
    r'"(password|token|authorization|user_token)"\s*:\s*"[^"]*"',
    re.IGNORECASE,
)


def _scrub_details(details: dict[str, object], secrets: tuple[str, ...]) -> dict[str, object]:
    """Drop secret keys, mask them inside strings, then redact wholesale if a value leaks."""

    def strip(value: object) -> object:
        if isinstance(value, dict):
            return {
                str(key): strip(item)
                for key, item in value.items()
                if not (isinstance(key, str) and key.lower() in _SECRET_KEYS)
            }
        if isinstance(value, list):
            return [strip(item) for item in value]
        if isinstance(value, str):
            # 保留 JSON 键内联掩码（含 authorization/user_token），再复用统一
            # redact_text 掩掉 URL userinfo / Bearer / token=...。
            return redact_text(_SECRET_TEXT.sub(r'"\1":"***"', value))
        return value

    cleaned = strip(details)
    assert isinstance(cleaned, dict)
    if any(secret and secret in repr(cleaned) for secret in secrets):
        return {"redacted": True}
    return cleaned


def _write_failure(
    task: TaskMessage, params: CallParams, token: str, outcome: dict[str, object]
) -> ResultMessage:
    """Map a failed write by body ``errorCode``; never E_TASK_FAILED on 5xx alone."""
    status_raw = outcome["status"]
    status = status_raw if isinstance(status_raw, int) else 0
    payload = _json_payload(outcome.get("body"))
    raw_code = _body_error_code(payload)
    error_msg = _body_error_msg(payload)
    if raw_code is None:
        code = ErrorCode.E_INTERNAL
        message = f"crip_call 写请求失败（HTTP {status}）"
    elif raw_code in _BODY_CODE_MAP:
        code = _BODY_CODE_MAP[raw_code]
        label = _BODY_CODE_MESSAGES.get(raw_code, "平台返回业务错误")
        message = f"crip_call 写请求失败（HTTP {status}）：{label}"
        if error_msg and error_msg not in message:
            message += f"（{error_msg}）"
    else:
        # C-04：未知码保留原始 errorCode 并附 errorMsg，不吞成通用错误。
        code = ErrorCode.E_INTERNAL
        message = f"crip_call 写请求失败（HTTP {status}）：平台错误码 {raw_code}"
        if error_msg:
            message += f"（{error_msg}）"
    details: dict[str, object] = {"status": status, "body": outcome.get("body", "")}
    if raw_code is not None:
        details["error_code"] = raw_code
    if error_msg:
        details["error_msg"] = error_msg
    details = _scrub_details(details, (params.password, token, f"Bearer {token}"))
    return _result(
        task,
        TaskOutcome.FAILED,
        error=ErrorObject(
            code=code,
            message=message,
            retryable=False,
            source=ErrorSource.EDGE_AGENT,
            request_id=task.request_id,
            details=details,
        ),
    )


def _unverified_fields(params: CallParams) -> list[str]:
    return sorted(key for key in params.body if key in UNVERIFIED_FIELDS)


def _rfc3339(epoch_ms: int) -> str:
    moment = datetime.fromtimestamp(epoch_ms / 1000, tz=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _impact(params: CallParams) -> list[str]:
    items = [f"将执行 {params.method} {params.path}"]
    if params.body:
        items.append(f"将写入 {len(params.body)} 个字段：{', '.join(sorted(params.body))}")
    if params.target:
        items.append(f"执行位置：{params.target}")
    return items


def _before_value(
    params: CallParams, read: tuple[object, str, dict[str, object]]
) -> tuple[object, str, dict[str, object]]:
    before, source, detail = read
    if source == "unavailable" and params.before is not None:
        return params.before, "user", {"path": detail.get("path")}
    return before, source, detail


async def _write_r2_plan(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
) -> ResultMessage:
    """T1：读 before 后返回 plan + 自包含 token，绝不发出写请求。"""
    list_path, key = _read_target(params.path or "")
    before: object = None
    before_source = "unavailable"
    before_detail: dict[str, object] = {"path": params.path, "reason": "no_reader"}
    if list_path:
        await sink.report("reading-before", None)
        before, before_source, before_detail = await _read_value(
            client, params, token, list_path, key
        )
    before, before_source, before_detail = _before_value(
        params, (before, before_source, before_detail)
    )
    confirm_token = confirmation.issue(_params_core(params))
    # C-07：plan 带来源与取数时间，避免盲签。
    plan: dict[str, object] = {
        "method": params.method,
        "path": params.path,
        "body": params.body,
        "before": before,
        "before_source": before_source,
        "before_read_at": _rfc3339(_now_ms()),
        "impact": _impact(params),
        "unverified_fields": _unverified_fields(params),
    }
    if before_source == "unavailable":
        plan["before_source_detail"] = before_detail
    data = _base_data(params.op)
    data.update(
        {
            "plan": plan,
            "confirm_token": confirm_token,
            "risk_level": params.risk,
        }
    )
    return _result(task, TaskOutcome.SUCCEEDED, data=data)


async def _write_r2(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
) -> ResultMessage:
    """T2：重读 before → 写 → 回读，并回传 confirmation。"""
    list_path, key = _read_target(params.path or "")
    before: object = None
    before_source = "unavailable"
    before_detail: dict[str, object] = {"path": params.path, "reason": "no_reader"}
    if list_path:
        await sink.report("reading-before", None)
        before, before_source, before_detail = await _read_value(
            client, params, token, list_path, key
        )
    before, before_source, before_detail = _before_value(
        params, (before, before_source, before_detail)
    )
    await sink.report("writing", None)
    outcome = await call_api(client, params, token)
    status_value = outcome["status"]
    if isinstance(status_value, int) and status_value >= 400:
        return _write_failure(task, params, token, outcome)
    await sink.report("reading-after", None)
    after, after_source, after_detail, primary = await _read_after(
        client, params, token, list_path, key, outcome
    )

    confirm_token = params.confirm_token or ""
    issued_at = confirmation.issued_at_ms(confirm_token) or _now_ms()
    data = _call_data(params, outcome)
    data.update(_before_fields(before, before_source, before_detail))
    data.update(
        {
            "after": after,
            "confirmation": {
                "token_sha256_prefix": hashlib.sha256(confirm_token.encode()).hexdigest()[:8],
                "issued_at": _rfc3339(issued_at),
                "used_at": _rfc3339(_now_ms()),
            },
            "unverified_fields": _unverified_fields(params),
        }
    )
    data.update(
        _verify_verdict(
            params.path,
            list_path,
            key,
            primary,
            after,
            after_source,
            after_detail,
            params.body,
        )
    )
    return _result(task, TaskOutcome.SUCCEEDED, data=data)


#: 阈值**写入**端点。CAISA 4.0 起 `/configs` 只写库、引擎不读（实测返回 200 但参数不生效，
#: 属"假成功"）；必须走 `caisa_v4` 版本。`fields` 仍要显式列出，否则字段被静默忽略。
_THRESHOLD_CONFIGS: Final[str] = "/vam/stream/job/combination/caisa_v4/configs"


def _find_combination(payload: object, algorithm_id: object) -> dict[str, object] | None:
    rows = _list_entries(payload)
    if not rows and isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            rows = _list_entries(data)
    for row in rows:
        if row.get("algorithm_id") == algorithm_id:
            return row
    return None


def _threshold_doc(row: dict[str, object]) -> dict[str, object] | None:
    raw = row.get("threshold_v4")
    doc: object = raw
    if isinstance(raw, str):
        try:
            doc = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(doc, dict) or not isinstance(doc.get("vals"), list):
        return None
    return doc


def _threshold_values(doc: dict[str, object]) -> dict[str, object]:
    values: dict[str, object] = {}
    rows = doc.get("vals")
    if isinstance(rows, list):
        for item in rows:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                values[item["name"]] = item.get("vals")
    return values


async def _get_threshold_config(
    client: httpx.AsyncClient, params: CallParams, token: str
) -> dict[str, object] | None:
    response, _ = await _request(
        client,
        params.base_url,
        "GET",
        _THRESHOLD_CONFIGS,
        headers={"Authorization": f"Bearer {token}"},
        query={"job_id": params.job_id or "", "page_size": "200"},
    )
    if response.status_code >= 400:
        return None
    try:
        payload: object = response.json()
    except ValueError:
        return None
    row = _find_combination(payload, params.algorithm_id)
    if row is None:
        return None
    return _threshold_doc(row)


async def _threshold_rw(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
) -> ResultMessage:
    """§1.6：读组合配置 → 按名改 vals → 整体写回 → 回读比对（R1）。"""
    job_id = params.job_id or ""
    names = [str(patch["name"]) for patch in params.patches]
    await sink.report("reading-before", None)
    doc = await _get_threshold_config(client, params, token)
    if doc is None:
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_invalid_params_error(
                task.request_id,
                f"任务 {job_id} 中找不到算法 {params.algorithm_id} 的阈值配置",
            ),
        )
    before = _threshold_values(doc)
    unknown = [name for name in names if name not in before]
    if unknown:
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_invalid_params_error(task.request_id, f"阈值中不存在参数：{', '.join(unknown)}"),
        )
    new_values = dict(before)
    for patch in params.patches:
        new_values[str(patch["name"])] = patch["vals"]
    write_doc = copy.deepcopy(doc)
    written_vals = write_doc.get("vals")
    if isinstance(written_vals, list):
        for item in written_vals:
            if isinstance(item, dict) and item.get("name") in new_values:
                item["vals"] = new_values[str(item["name"])]
    write_body: dict[str, object] = {
        "job_id": job_id,
        "fields": ["threshold_v4"],
        "algorithm_ids": [params.algorithm_id],
        "threshold_v4": json.dumps(write_doc, ensure_ascii=False),
    }
    await sink.report("writing", None)
    response, duration_ms = await _request(
        client,
        params.base_url,
        "POST",
        _THRESHOLD_CONFIGS,
        headers={"Authorization": f"Bearer {token}"},
        json_body=write_body,
    )
    if response.status_code >= 400:
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_task_failed_error(
                task.request_id,
                f"crip_call 阈值写回失败（HTTP {response.status_code}）",
                details={"status": response.status_code, "body": response.text},
            ),
        )
    await sink.report("reading-after", None)
    readback = await _get_threshold_config(client, params, token)
    after_values = _threshold_values(readback) if readback is not None else {}
    after = {name: after_values.get(name) for name in names}
    verified = readback is not None and all(after[name] == new_values[name] for name in names)
    data = _base_data(params.op)
    data.update(
        {
            "status": response.status_code,
            "duration_ms": duration_ms,
            "risk_level": "R1",
            "before": {name: before[name] for name in names},
            "after": after,
            "before_source": "api",
            "verified": verified,
            "changed": [name for name in names if before[name] != new_values[name]],
            "patches": params.patches,
            "unverified_fields": [],
        }
    )
    return _result(task, TaskOutcome.SUCCEEDED, data=data)


def _summarize_value(value: object) -> object:
    """P13-007：逐条 before/after 超过 512 字节时只留 preview，控制整包 < 32 KB。"""
    if value is None:
        return None
    encoded = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
    if len(encoded) <= _BATCH_VALUE_LIMIT:
        return value
    return {
        "truncated": True,
        "preview": encoded[:_BATCH_VALUE_LIMIT].decode("utf-8", "ignore"),
    }


def _write_verdict(data: dict[str, object]) -> dict[str, object]:
    """R11 §1.3 + P13-007：摘要化透传 before/after/verified/unverified_fields。"""
    if "verified" not in data:
        return {}
    verdict: dict[str, object] = {
        "before": _summarize_value(data.get("before")),
        "after": _summarize_value(data.get("after")),
        "verified": data.get("verified"),
        "unverified_fields": data.get("unverified_fields", []),
    }
    for key in ("verify_reason", "verify_hint", "server_overridden"):
        if key in data:
            verdict[key] = data[key]
    return verdict


def _batch_entry(
    index: int,
    ok: bool,
    code: str,
    message: str,
    verdict: dict[str, object] | None = None,
) -> dict[str, object]:
    """逐条摘要：定位信息 + 写 item 的 before/after/verified，message 截断到 200 字符。"""
    entry: dict[str, object] = {
        "index": index,
        "ok": ok,
        "code": code,
        "message": message[:_BATCH_MESSAGE_LIMIT],
    }
    if verdict:
        entry.update(verdict)
    return entry


async def _batch_call_item(
    client: httpx.AsyncClient, item: CallParams, token: str, task: TaskMessage, sink: ProgressSink
) -> tuple[bool, str, str, dict[str, object]]:
    """单条 call：GET/R0 直接请求；R1 复用 ``_write_r1`` 的读改写。"""
    if item.method not in (None, "GET") and item.risk == "R1":
        result = await _write_r1(client, item, token, task, sink)
        if result.error is not None:
            return False, result.error.code.value, result.error.message, {}
        data = result.data or {}
        status = data.get("status")
        message = f"HTTP {status}" if isinstance(status, int) else "OK"
        return True, "OK", message, _write_verdict(data)

    outcome = await call_api(client, item, token)
    status = outcome["status"]
    if isinstance(status, int) and status >= 400:
        raw_code = _body_error_code(_json_payload(outcome.get("body")))
        code = (
            ErrorCode.E_INTERNAL
            if raw_code is None
            else _BODY_CODE_MAP.get(raw_code, ErrorCode.E_INTERNAL)
        )
        return False, code.value, f"HTTP {status}", {}
    return True, "OK", f"HTTP {status}", {}


async def _batch_item(
    client: httpx.AsyncClient, item: CallParams, token: str, task: TaskMessage, sink: ProgressSink
) -> tuple[bool, str, str, dict[str, object]]:
    try:
        if item.op == "threshold":
            result = await _threshold_rw(client, item, token, task, sink)
            if result.error is not None:
                return False, result.error.code.value, result.error.message, {}
            return True, "OK", "阈值已写回", _write_verdict(result.data or {})
        return await _batch_call_item(client, item, token, task, sink)
    except CripHttpError as exc:
        message = "请求超时" if exc.kind == "timeout" else "无法连接平台"
        return False, ErrorCode.E_TASK_FAILED.value, message, {}


async def _batch(
    client: httpx.AsyncClient,
    params: CallParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
) -> ResultMessage:
    """§1.1：严格顺序执行，任一失败即停；失败时用 ``details.items`` 承载逐条结果。"""
    entries: list[dict[str, object]] = []
    failed: int | None = None
    unverified = False
    for index, item in enumerate(params.items):
        ok, code, message, verdict = await _batch_item(client, item, token, task, sink)
        # E_TASK_UNKNOWN 表示不知道是否生效，按失败处理并停止。
        if code == ErrorCode.E_TASK_UNKNOWN.value:
            ok = False
        entries.append(_batch_entry(index, ok, code, message, verdict))
        if not ok:
            failed = index
            break
        if verdict.get("verified") is False:
            failed = index
            unverified = True
            break

    data = _base_data(params.op)
    data.update({"count": len(params.items), "executed": len(entries), "items": entries})
    if failed is None:
        data["succeeded"] = True
        return _result(task, TaskOutcome.SUCCEEDED, data=data)

    # MCP-003：失败结果顶层不得带 `data`，逐条结果只放 `error.details.items`。
    reason = (
        f"批量第 {failed + 1} 条写请求成功但未通过回读验证，后续未执行"
        if unverified
        else f"批量第 {failed + 1} 条失败，后续未执行"
    )
    return _result(
        task,
        TaskOutcome.FAILED,
        error=_task_failed_error(
            task.request_id,
            reason,
            details={"items": entries, "failed_index": failed, "succeeded": False},
        ),
    )


# --- R15 C-09: op="flow" 多步确认执行 --------------------------------------

_FLOW_MAX_STEPS: Final[int] = 8
_FLOW_ROLLBACK_HINT: Final[str] = (
    "flow 失败即停、不自动回滚：已完成的步骤需人工复核，必要时手动清理"
    "（例如删除已创建的任务）"
)
# 步骤 body 里的动态字段：``${stepN.data.some.key}``，N 从 1 开始（与 human 可读一致）。
_FLOW_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(
    r"\$\{step(\d+)((?:\.[A-Za-z0-9_-]+)*)\}"
)
_FLOW_CONFIRM_REQUIRED: Final[str] = "flow 需要确认：确认 plan 后携带 confirm_token 重试"


class _PlaceholderError(ValueError):
    """步骤 body 里的占位符无法用前序步骤的响应解析。"""


@dataclass(frozen=True, slots=True)
class FlowStep:
    """一条已校验的链式步骤；``index`` 从 0 开始，仅供结果定位。"""

    index: int
    method: str
    path: str
    body: dict[str, object]
    query: dict[str, str]
    risk: str


@dataclass(frozen=True, slots=True)
class FlowParams:
    """已校验的 ``op="flow"`` 参数。"""

    base_url: str
    username: str
    password: str
    steps: tuple[FlowStep, ...]
    timeout_ms: int
    confirmed: bool
    confirm_token: str | None


def _flow_steps(raw: object) -> tuple[FlowStep, ...]:
    if not isinstance(raw, list) or not raw:
        raise ParamError("op=flow 的 steps 必须是非空数组")
    if len(raw) > _FLOW_MAX_STEPS:
        raise ParamError(f"op=flow 的 steps 最多 {_FLOW_MAX_STEPS} 步，收到 {len(raw)} 步")
    steps: list[FlowStep] = []
    for index, entry in enumerate(raw):
        number = index + 1
        if not isinstance(entry, dict):
            raise ParamError(f"op=flow 的第 {number} 步必须是对象")
        # 复用单条 call 的校验，错误信息补上步骤号。
        try:
            method = _method(entry)
            path = _path(entry)
            body = _body(entry)
            query = _query(entry)
            risk = _risk(entry, method, path)
        except ParamError as exc:
            raise ParamError(f"op=flow 的第 {number} 步：{exc}") from exc
        steps.append(
            FlowStep(
                index=index,
                method=method,
                path=path,
                body=body,
                query=query,
                risk=risk,
            )
        )
    return tuple(steps)


def _parse_flow(params: dict[str, object]) -> FlowParams:
    return FlowParams(
        base_url=_base_url(params),
        username=_credential(params, "username"),
        password=_credential(params, "password"),
        steps=_flow_steps(params.get("steps")),
        timeout_ms=_timeout_ms(params),
        confirmed=_confirmed(params),
        confirm_token=_confirm_token(params),
    )


def _flow_core(fp: FlowParams) -> dict[str, object]:
    """整链结构哈希：顺序或任一步的 method/path/body/query 变化都会换掉 token。"""
    return {
        "op": "flow",
        "base_url": fp.base_url,
        "steps": [
            {"method": s.method, "path": s.path, "body": s.body, "query": s.query}
            for s in fp.steps
        ],
    }


def _flow_risk(fp: FlowParams) -> str:
    """链中任何一步是 R1/R2，整链按 R2 处理。"""
    return "R0" if all(step.risk == "R0" for step in fp.steps) else "R2"


def _placeholder_value(
    placeholder: str, source: int, keys: list[str], responses: dict[int, object]
) -> str:
    if source not in responses:
        raise _PlaceholderError(
            f"占位符 {placeholder} 无法解析：第 {source} 步没有响应数据"
        )
    node: object = responses[source]
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            missing = ".".join(keys) or "根节点"
            raise _PlaceholderError(
                f"占位符 {placeholder} 无法解析：第 {source} 步响应中缺少 {missing}"
            )
        node = node[key]
    if isinstance(node, (dict, list)):
        return json.dumps(node, ensure_ascii=False)
    return str(node)


def _resolve_body(value: object, responses: dict[int, object]) -> object:
    """把 body 中的 ``${stepN.path}`` 用第 N 步的响应 data 展开。"""
    if isinstance(value, str):

        def _replace(match: re.Match[str]) -> str:
            keys = [part for part in match.group(2).split(".") if part]
            return _placeholder_value(match.group(0), int(match.group(1)), keys, responses)

        return _FLOW_PLACEHOLDER.sub(_replace, value)
    if isinstance(value, dict):
        return {str(key): _resolve_body(item, responses) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_body(item, responses) for item in value]
    return value


def _flow_failure(
    task: TaskMessage,
    step: FlowStep,
    completed: list[dict[str, object]],
    executed: list[dict[str, object]],
    code: ErrorCode,
    reason: str,
) -> ResultMessage:
    """fail-fast：只回报已完成的步骤、失败步骤与人工回滚提示，不回滚。"""
    return _result(
        task,
        TaskOutcome.FAILED,
        error=_task_failed_error(
            task.request_id,
            f"flow 第 {step.index + 1} 步失败（{reason}），后续步骤未执行",
            details={
                "succeeded": False,
                "completed_steps": completed,
                "failed_step": {
                    "index": step.index,
                    "method": step.method,
                    "path": step.path,
                    "code": code.value,
                    "message": reason,
                },
                "executed_steps": executed,
                "rollback_hint": _FLOW_ROLLBACK_HINT,
            },
            code=code,
        ),
    )


def _flow_plan(fp: FlowParams, task: TaskMessage) -> ResultMessage:
    """第一阶段：不发业务请求，只回 plan（逐 step 影响面）与整链 token。

    形状与 R2 单条 T1 一致（``data.plan`` + ``data.confirm_token``）：token 不能放进
    ``error.details``，出口脱敏会按 ``_token`` 后缀把它整体掩码掉。
    """
    steps: list[dict[str, object]] = []
    for step in fp.steps:
        impact = [f"将执行 {step.method} {step.path}"]
        if step.body:
            impact.append(f"将写入 {len(step.body)} 个字段：{', '.join(sorted(step.body))}")
        steps.append(
            {
                "index": step.index,
                "method": step.method,
                "path": step.path,
                "risk": step.risk,
                "impact": impact,
            }
        )
    # 与 R2 单条 T1 同形：plan 与 token 只在成功结果的 data 里。
    data: dict[str, object] = {
        "op": "flow",
        "confirmation_required": True,
        "risk_level": "R2",
        "hint": _FLOW_CONFIRM_REQUIRED,
        "plan": {
            "step_count": len(steps),
            "impact": [f"共 {len(steps)} 步，按顺序执行，任一步失败即停"],
            "steps": steps,
        },
        "confirm_token": confirmation.issue(_flow_core(fp)),
        "rollback_hint": _FLOW_ROLLBACK_HINT,
    }
    return _result(task, TaskOutcome.SUCCEEDED, data=data)


async def _flow_execute(
    client: httpx.AsyncClient,
    fp: FlowParams,
    token: str,
    task: TaskMessage,
    sink: ProgressSink,
    risk: str,
) -> ResultMessage:
    """严格顺序执行；占位符解析失败或任一步失败即停。"""
    responses: dict[int, object] = {}
    completed: list[dict[str, object]] = []
    executed: list[dict[str, object]] = []
    secrets = (fp.password, token, f"Bearer {token}")
    for step in fp.steps:
        try:
            body = _resolve_body(step.body, responses)
        except _PlaceholderError as exc:
            return _flow_failure(
                task, step, completed, executed, ErrorCode.E_INVALID_PARAMS, str(exc)
            )
        assert isinstance(body, dict)
        # 审计用：实际下发的参数，去掉 token/password 等敏感键。
        executed.append(
            _scrub_details(
                {
                    "index": step.index,
                    "method": step.method,
                    "path": step.path,
                    "query": step.query,
                    "body": body,
                },
                secrets,
            )
        )
        await sink.report("flow-reading" if step.method == "GET" else "flow-writing", None)
        call_params = CallParams(
            op="flow",
            base_url=fp.base_url,
            username=fp.username,
            password=fp.password,
            method=step.method,
            path=step.path,
            query=step.query,
            body=body,
            risk=step.risk,
        )
        outcome = await call_api(client, call_params, token)
        payload = _json_payload(outcome.get("body"))
        # 占位符按 1 基步骤号索引，与 ``${stepN...}`` 对齐。
        responses[step.index + 1] = payload
        status = outcome["status"]
        if isinstance(status, int) and status >= 400:
            raw_code = _body_error_code(payload)
            code = (
                ErrorCode.E_INTERNAL
                if raw_code is None
                else _BODY_CODE_MAP.get(raw_code, ErrorCode.E_INTERNAL)
            )
            return _flow_failure(task, step, completed, executed, code, f"HTTP {status}")
        completed.append(
            {
                "index": step.index,
                "method": step.method,
                "path": step.path,
                "status_code": status,
            }
        )

    data = _base_data("flow")
    data.update(
        {
            "risk_level": risk,
            "succeeded": True,
            "completed_steps": completed,
            "executed_steps": executed,
        }
    )
    return _result(task, TaskOutcome.SUCCEEDED, data=data)


async def _flow_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`op="flow"`：两阶段确认 + 顺序执行（不新增错误码，复用现有码表）。"""
    raw = task.params if isinstance(task.params, dict) else {}
    try:
        fp = _parse_flow(raw)
    except ParamError as exc:
        _log.warning("crip_call flow 参数非法 task_id=%s detail=%s", task.task_id, exc)
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_invalid_params_error(task.request_id, str(exc)),
        )

    risk = _flow_risk(fp)
    if risk == "R2":
        if fp.confirm_token is None:
            return _flow_plan(fp, task)
        if not fp.confirmed:
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_invalid_params_error(
                    task.request_id, "flow 需要确认：必须显式带 confirmed=true"
                ),
            )
        reason = confirmation.verify(fp.confirm_token, _flow_core(fp))
        if reason is not None:
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_invalid_params_error(
                    task.request_id, _CONFIRM_FAILURE.get(reason, "确认无效")
                ),
            )

    await sink.report("logging-in", None)
    base = CallParams(
        op="flow",
        base_url=fp.base_url,
        username=fp.username,
        password=fp.password,
        timeout_ms=fp.timeout_ms,
    )
    try:
        async with build_client(fp.timeout_ms) as client:
            response = await _login_cached(client, base, _USER_AGENT)
            payload = _json_payload(response.text)
            raw_code = _body_error_code(payload)
            error_msg = _body_error_msg(payload)
            if response.status_code != 200 or (raw_code is not None and raw_code != 0):
                return _login_rejected(
                    task,
                    "flow",
                    status=response.status_code,
                    raw_code=raw_code,
                    error_msg=error_msg,
                )
            token = _user_token(payload)
            if token is None:
                return _login_rejected(
                    task,
                    "flow",
                    status=response.status_code,
                    raw_code=raw_code,
                    error_msg=error_msg,
                    missing_token=True,
                )
            return await _flow_execute(client, fp, token, task, sink, risk)
    except asyncio.CancelledError:
        raise
    except CripHttpError as exc:
        if exc.kind == "timeout":
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_task_failed_error(
                    task.request_id,
                    "crip_call flow 请求超时",
                    details={"timed_out": True},
                    code=ErrorCode.E_TASK_UNKNOWN if risk == "R2" else ErrorCode.E_TASK_FAILED,
                ),
            )
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_task_failed_error(
                task.request_id, "crip_call 无法连接平台", details={"reachable": False}
            ),
        )


async def crip_call_action(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    """`crip_call` 的 handler：登录后按 op 取 token 或转发一次业务请求。"""
    if isinstance(task.params, dict) and task.params.get("op") == "upload":
        from coglink.actions import crip_upload

        return await crip_upload.upload_action(task, sink)
    if isinstance(task.params, dict) and task.params.get("op") == "flow":
        return await _flow_action(task, sink)
    try:
        params = parse_params(task.params)
    except ParamError as exc:
        _log.warning("crip_call 参数非法 task_id=%s detail=%s", task.task_id, exc)
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_invalid_params_error(task.request_id, str(exc)),
        )

    unverified = _unverified_fields(params)
    # T2 已由 T1 校验过「知情同意」，这里不再重复拦截（规格 §1.3）。
    if (
        params.method not in (None, "GET")
        and unverified
        and not params.acknowledge_unverified
        and not (params.risk == "R2" and params.confirm_token is not None)
    ):
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_invalid_params_error(
                task.request_id,
                f"未验证字段需要 acknowledge_unverified=true：{', '.join(unverified)}",
            ),
        )

    # T2：先验 token（签名 → 参数 → 过期 → 重放），任何失败都不发请求。
    if params.risk == "R2" and params.confirm_token is not None:
        reason = confirmation.verify(params.confirm_token, _params_core(params))
        if reason is not None:
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_invalid_params_error(
                    task.request_id, _CONFIRM_FAILURE.get(reason, "确认无效")
                ),
            )

    await sink.report("logging-in", None)

    try:
        async with build_client(params.timeout_ms) as client:
            response = await _login_cached(client, params, _USER_AGENT, force=params.op == "login")
            payload = _json_payload(response.text)
            raw_code = _body_error_code(payload)
            error_msg = _body_error_msg(payload)
            # R18-B1：登录回包任一异常都判失败，不能让 op=login 在无 token 时成功。
            if response.status_code != 200 or (raw_code is not None and raw_code != 0):
                return _login_rejected(
                    task,
                    params.op,
                    status=response.status_code,
                    raw_code=raw_code,
                    error_msg=error_msg,
                )

            token = _user_token(payload)
            if token is None:
                return _login_rejected(
                    task,
                    params.op,
                    status=response.status_code,
                    raw_code=raw_code,
                    error_msg=error_msg,
                    missing_token=True,
                )

            if params.op == "login":
                data = _base_data(params.op)
                login_data = _login_data(
                    cast("dict[str, object]", payload),
                    expose_token=params.expose_token,
                    token=token,
                )
                data.update(login_data)
                return _result(task, TaskOutcome.SUCCEEDED, data=data)

            if params.op == "batch":
                return await _batch(client, params, token, task, sink)

            if params.op == "threshold":
                return await _threshold_rw(client, params, token, task, sink)

            if params.method != "GET" and params.risk == "R2":
                if params.confirm_token is None:
                    return await _write_r2_plan(client, params, token, task, sink)
                return await _write_r2(client, params, token, task, sink)

            if params.method != "GET" and params.risk == "R1":
                return await _write_r1(client, params, token, task, sink)

            # 平台 5xx 带业务 errorCode 也算正常回包（P10-012 ①）：原样回报状态码。
            outcome = await call_api(client, params, token)
            if outcome["status"] == 401:
                # 缓存的令牌被平台提前判过期：丢弃后只重新登录一次。
                _login_cache_drop(params)
                retried = await _login_exchange(client, params, _USER_AGENT)
                _store_login_response(params, retried)
                retry_token = _user_token(retried.json()) if retried.status_code == 200 else None
                if retry_token is not None:
                    outcome = await call_api(client, params, retry_token)
            return _result(task, TaskOutcome.SUCCEEDED, data=_call_data(params, outcome))
    except asyncio.CancelledError:
        raise
    except CripHttpError as exc:
        if exc.kind == "timeout":
            _log.warning(
                "crip_call 超时 task_id=%s base_url=%s error=%r",
                task.task_id,
                params.base_url,
                exc.__cause__,
            )
            return _result(
                task,
                TaskOutcome.FAILED,
                error=_task_failed_error(
                    task.request_id,
                    "crip_call 请求超时",
                    details={"timed_out": True},
                    # 写请求失联后无法判断是否已生效：E_TASK_UNKNOWN，且永不自动重试。
                    code=(
                        ErrorCode.E_TASK_FAILED
                        if params.method in (None, "GET")
                        else ErrorCode.E_TASK_UNKNOWN
                    ),
                ),
            )
        _log.warning(
            "crip_call 不可达 task_id=%s base_url=%s error=%r",
            task.task_id,
            params.base_url,
            exc.__cause__,
        )
        return _result(
            task,
            TaskOutcome.FAILED,
            error=_task_failed_error(
                task.request_id, "crip_call 无法连接平台", details={"reachable": False}
            ),
        )
