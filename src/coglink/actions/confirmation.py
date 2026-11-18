"""P11 W-2: 自包含的 R2 确认凭据（规格 §1.3）。

token = base64url(issued_at_ms(8B) ‖ params_core_hash(32B) ‖ HMAC(32B))

过期、参数绑定、验签全部由 token 自身承载；唯一的状态是 5 分钟防重放集合。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Final

_TTL_MS: Final[int] = 5 * 60 * 1000
_PAYLOAD_BYTES: Final[int] = 8 + 32
_TOKEN_BYTES: Final[int] = _PAYLOAD_BYTES + 32

_key: bytes | None = None
_replay: dict[str, int] = {}


def new_key() -> bytes:
    """进程内随机 32 字节密钥；首次调用生成，之后复用。"""
    global _key
    if _key is None:
        _key = secrets.token_bytes(32)
    return _key


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def params_hash(params_core: dict[str, object]) -> bytes:
    return hashlib.sha256(canonical_json(params_core)).digest()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sign(payload: bytes) -> bytes:
    return hmac.new(new_key(), payload, hashlib.sha256).digest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(token: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError):
        return None


def issue(params_core: dict[str, object], *, now_ms: int | None = None) -> str:
    """签发一个绑定 ``params_core`` 的确认凭据。"""
    issued_at = _now_ms() if now_ms is None else int(now_ms)
    payload = issued_at.to_bytes(8, "big") + params_hash(params_core)
    return _b64encode(payload + _sign(payload))


def issued_at_ms(token: str) -> int | None:
    """读取 token 内被签名的签发时间；仅用于已验签后的展示。"""
    raw = _b64decode(token)
    if raw is None or len(raw) != _TOKEN_BYTES:
        return None
    return int.from_bytes(raw[:8], "big")


def verify(token: str, params_core: dict[str, object], *, now_ms: int | None = None) -> str | None:
    """按 签名 → 参数 → 过期 → 重放 的顺序校验；通过返回 ``None``。"""
    raw = _b64decode(token)
    if raw is None or len(raw) != _TOKEN_BYTES:
        return "signature"

    issued_at = int.from_bytes(raw[:8], "big")
    core_hash = raw[8:_PAYLOAD_BYTES]
    signature = raw[_PAYLOAD_BYTES:]

    if not hmac.compare_digest(signature, _sign(raw[:_PAYLOAD_BYTES])):
        return "signature"
    if not hmac.compare_digest(core_hash, params_hash(params_core)):
        return "params"

    now = _now_ms() if now_ms is None else int(now_ms)
    if now - issued_at >= _TTL_MS:
        return "expired"

    replay_key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    if replay_key in _replay:
        return "replayed"

    _replay[replay_key] = issued_at
    cutoff = now - _TTL_MS
    for stale in [key for key, stamp in _replay.items() if stamp <= cutoff]:
        del _replay[stale]
    return None


def reset_for_tests() -> None:
    """清空密钥与防重放集合（仅测试用）。"""
    global _key
    _key = None
    _replay.clear()
