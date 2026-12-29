"""Shared CA input validation for release tooling."""

from __future__ import annotations

import hashlib
import re
import ssl

_PEM_CERT_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----"
)
_PRIVATE_KEY_MARKERS = (
    "-----BEGIN " + "PRIVATE KEY-----",
    "-----BEGIN " + "RSA " + "PRIVATE KEY-----",
    "-----BEGIN " + "EC " + "PRIVATE KEY-----",
    "-----BEGIN " + "OPENSSH " + "PRIVATE KEY-----",
)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def normalize_ca_pem(value: object, *, label: str, allow_empty: bool = True) -> str | None:
    """Return one canonical PEM certificate or ``None`` for an empty optional value."""
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是 PEM 文本")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        if allow_empty:
            return None
        raise ValueError(f"{label} 不能为空")
    if any(marker in normalized for marker in _PRIVATE_KEY_MARKERS):
        raise ValueError(f"{label} 不得包含私钥")
    if (
        normalized.count("-----BEGIN CERTIFICATE-----") != 1
        or normalized.count("-----END CERTIFICATE-----") != 1
        or _PEM_CERT_RE.fullmatch(normalized) is None
    ):
        raise ValueError(f"{label} 必须包含单张 PEM CERTIFICATE")

    pem = normalized + "\n"
    try:
        ssl.PEM_cert_to_DER_cert(pem)
        ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError):
        raise ValueError(f"{label} 不是有效的 PEM 证书") from None
    return pem


def normalize_sha256(value: object, *, label: str = "ca_sha256") -> str | None:
    """Normalize an optional SHA-256 fingerprint and reject malformed values."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是 SHA256 指纹")
    raw = value.strip()
    if not raw:
        return None
    normalized = raw.replace(":", "").lower()
    if _SHA256_RE.fullmatch(normalized) is None:
        raise ValueError(f"{label} 必须是 64 位 SHA256 指纹")
    return normalized


def ca_sha256(pem: str) -> str:
    """Return the SHA-256 fingerprint of a normalized PEM certificate."""
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def validate_ca_fingerprint(pem: str | None, expected: object, *, label: str) -> str | None:
    """Validate an optional expected fingerprint and return its normalized form."""
    normalized = normalize_sha256(expected, label="ca_sha256")
    if normalized is None:
        return None
    if pem is None:
        raise ValueError(f"{label} 缺少 CA 证书，无法核对 ca_sha256")
    if ca_sha256(pem) != normalized:
        raise ValueError(f"{label} 的 SHA256 指纹不符")
    return normalized


__all__ = ["ca_sha256", "normalize_ca_pem", "normalize_sha256", "validate_ca_fingerprint"]
