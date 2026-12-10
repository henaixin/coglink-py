"""脱敏：日志、错误 `details`、诊断输出共用的唯一实现（P1-02）。

`03` §一 对 `details` 的约束是「禁止放密码、token、正文」；`08` §八 对日志没有单独再讲一遍，
但 SEC-001 的判据是「日志搜索 secret/token/密码 → 无明文」。两处是同一件事，所以只有一份实现：
出口（日志 formatter、错误对象）统一调用这里，而不是让每个调用点自己记得别写。

判定分两层，缺一不可：

1. **按字段名**：`token` / `secret` / `password` / `authorization` / `Set-Cookie` 等键，值整体掩码；
2. **按文本形态**：`Bearer xxx`、`token=xxx`、`postgresql://user:pw@host` 这类内联凭据，
   即使被 `%s` 拼进一句话也能拦住。

反向的坑也要挡住：`token_store`（存放模式）、`client_token_ref`（keyring 条目名）**不是** secret，
把它们掩掉会让排障时连「凭据放在哪」都看不到。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from ipaddress import IPv6Address
from typing import Final
from urllib.parse import urlsplit

from pydantic import SecretStr

__all__ = [
    "MASK",
    "is_sensitive_key",
    "mask_center_url",
    "mask_center_urls_in_text",
    "redact",
    "redact_text",
    "redact_values",
    "sanitize",
]

#: 掩码形态。选固定串而不是「保留前 4 位」：前缀本身也可能是凭据的一部分。
MASK: Final = "******"

_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "bearer",
        "client_secret",
        "cookie",
        "credential",
        "credentials",
        "csrf_token",
        "device_secret",
        "password",
        "passwd",
        "private_key",
        "pwd",
        "secret",
        "secret_hash",
        "session",
        "session_id",
        "set_cookie",
        "token",
        "token_hash",
        "admin_password",
        "connection_password",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
    }
)

#: 名字像 secret、实际只是「凭据的位置」或元数据：掩掉只会让排障没法进行。
_SAFE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "token_store",
        "token_type",
        "token_ttl_days",
        "client_token_ref",
        "secret_ref",
    }
)

_SENSITIVE_SUFFIXES: Final[tuple[str, ...]] = (
    "_token",
    "_secret",
    "_password",
    "_passwd",
    "_api_key",
    "_private_key",
    "_credential",
)

_BEARER = re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9\-._~+/=]{4,})")
_KEY_VALUE = re.compile(
    r"(?i)\b(token|secret|password|passwd|pwd|api[_-]?key)\b(\"?)"
    r"(\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_URL_CREDENTIAL = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@]+:)(?P<password>[^@\s/]+)@"
)


_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+", re.IGNORECASE)
_IP_MASK = re.compile(r"\d+\.\*\*\*\.\*\*\*\.\d+\Z")


def mask_center_url(url: str) -> str:
    """Mask the host, keep the path and port, and drop credentials, query and fragment."""
    text = url.strip()
    if not text:
        return ""
    scheme, sep, rest = text.partition("://")
    address = rest if sep else text
    if not sep and address.count(":") >= 2 and not address.startswith("["):
        try:
            IPv6Address(address)
        except ValueError:
            pass
        else:
            return "[***]"
    try:
        address = re.sub(r"\[\*\*\*\](?=[:/?#]|$)", "[::]", address, count=1)
        parsed = urlsplit(f"//{address}")
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return "***"
    labels = host.split(".")
    if ":" in host or parsed.netloc.rsplit("@", 1)[-1].startswith("["):
        masked = "[***]"
    elif _IP_MASK.fullmatch(host) or labels[0].endswith("***"):
        masked = host
    elif len(labels) == 4 and all(part.isdigit() for part in labels):
        masked = f"{labels[0]}.***.***.{labels[3]}"
    elif len(labels) >= 2:
        head = labels[0]
        keep = head[:2] if len(head) > 2 else head[:1]
        masked = f"{keep}***." + ".".join(labels[1:])
    else:
        masked = f"{host[:2]}***"
    prefix = f"{scheme}://" if sep else ""
    port_text = f":{port}" if port is not None else ""
    return f"{prefix}{masked}{port_text}{parsed.path}"


def mask_center_urls_in_text(text: str) -> str:
    """Mask URLs in errors displayed by edge, including saved runtime status text."""
    return _URL_IN_TEXT.sub(lambda match: mask_center_url(match[0]), text)


def is_sensitive_key(key: str) -> bool:
    """键名是否必须整体掩码。`-` 与 `_` 视为同一个字符（`Set-Cookie` == `set_cookie`）。"""
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SAFE_KEYS:
        return False
    if normalized in _SENSITIVE_KEYS:
        return True
    return normalized.endswith(_SENSITIVE_SUFFIXES)


def redact_text(text: str) -> str:
    """把一句话里的内联凭据换成掩码；对已掩码的文本幂等。"""
    if not text:
        return text
    masked = _URL_CREDENTIAL.sub(lambda m: f"{m.group('prefix')}{MASK}@", text)
    masked = _BEARER.sub(lambda m: f"{m.group(1)} {MASK}", masked)
    return _KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{MASK}", masked)


def redact(value: object, *, key: str | None = None) -> object:
    """按需递归脱敏：`key` 命中敏感键则整体掩码，否则按类型继续下钻。"""
    if key is not None and is_sensitive_key(key):
        return MASK
    if isinstance(value, SecretStr):
        return MASK
    if isinstance(value, Mapping):
        return {str(item_key): redact(item, key=str(item_key)) for item_key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, BaseException):
        # 异常对象不能直接进 JSON；转成文本再脱敏，顺便保住类名。
        return redact_text(f"{type(value).__name__}: {value}")
    return value


def sanitize(mapping: Mapping[str, object]) -> dict[str, object]:
    """字典级脱敏：键名判敏感、值递归处理。日志字段与错误 `details` 都走这里。"""
    return {str(key): redact(value, key=str(key)) for key, value in mapping.items()}


def redact_values(value: object) -> object:
    """按值脱敏，**不看键名**：只把字符串里的内联凭据换掉。

    `head` / `tail` / `error_json` / `detail_json` 这类自由文本没有稳定的键名语义，
    按名掩码会漏（例如键叫 `message`、值里却是 `Bearer xxx`）。审计 `detail_json`
    走 `sanitize`（按名 + 按值），任务输出这类「已经是正文」的投影只走这里。
    """
    if isinstance(value, Mapping):
        return {str(key): redact_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_values(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value
