"""One-time client enrollment exchange.

The enrollment code is a bearer secret. This module never logs it, returns it, or
includes it in an exception. The center returns the new client token exactly once.
"""

from __future__ import annotations

import ssl
from dataclasses import dataclass

import httpx
from pydantic import SecretStr, ValidationError

from coglink.protocol.enroll import ClientEnrollResponse
from coglink.protocol.routes import CLIENT_ENROLL_PATH

__all__ = [
    "ENROLL_PLACEHOLDER",
    "EnrollmentError",
    "EnrollmentGrant",
    "request_client_enrollment",
]

#: Generic client packages ship this marker in identity fields until init runs.
ENROLL_PLACEHOLDER = "__enroll__"


class EnrollmentError(RuntimeError):
    """Enrollment failed; the message is safe to print and contains no secrets."""


@dataclass(frozen=True, slots=True)
class EnrollmentGrant:
    node_id: str
    client_token: SecretStr
    name: str


def _verify_for_ca(ca_pem: str | None) -> ssl.SSLContext | bool:
    if ca_pem is None or not ca_pem.strip():
        return True
    try:
        context = ssl.create_default_context(cadata=ca_pem)
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        return context
    except (ssl.SSLError, ValueError):
        raise EnrollmentError(
            "center.ca_pem 不是可用的 CA 证书；请从目标 center 重新获取通用 client 包"
        ) from None


def _response_error(status_code: int) -> EnrollmentError:
    if status_code == 400:
        return EnrollmentError(
            "中心拒绝了登记请求（E_INVALID_PARAMS，HTTP 400）；"
            "请确认 client 包与 center 版本匹配，"
            "或向管理员重新申请登记码"
        )
    if status_code == 401:
        return EnrollmentError(
            "登记码无效、已使用或已过期（E_AUTH_UNAUTHORIZED，HTTP 401）；"
            "请向管理员申请新的客户端登记码"
        )
    if status_code == 500:
        return EnrollmentError(
            "中心内部错误（E_INTERNAL，HTTP 500）；"
            "请稍后重试，若持续失败请联系 center 管理员"
        )
    return EnrollmentError(
        f"中心登记接口返回 HTTP {status_code}；请检查 center.api_url 与 center 服务状态"
    )


def _enroll_url(api_url: str) -> str:
    base = api_url.rstrip("/")
    if base.endswith("/api/v1"):
        base = base[: -len("/api/v1")]
    return base + CLIENT_ENROLL_PATH


def request_client_enrollment(
    *,
    code: str,
    api_url: str,
    ca_pem: str | None,
    connect_timeout_ms: int,
    client_version: str,
    transport: httpx.BaseTransport | None = None,
) -> EnrollmentGrant:
    """Exchange one enrollment code for a client identity.

    `transport` exists only to let tests use `httpx.MockTransport`; production
    callers omit it and get a normal TLS-verified HTTP client.
    """

    verify = _verify_for_ca(ca_pem)
    url = _enroll_url(api_url)
    timeout = connect_timeout_ms / 1000
    try:
        with httpx.Client(verify=verify, timeout=timeout, transport=transport) as http:
            response = http.post(
                url,
                json={"code": code, "client_version": client_version},
            )
    except httpx.HTTPError:
        raise EnrollmentError(
            "无法连接 center 登记接口；请检查 center.api_url、网络与 CA 配置"
        ) from None

    if response.status_code != 201:
        raise _response_error(response.status_code)

    try:
        parsed = ClientEnrollResponse.model_validate(response.json())
    except (ValueError, ValidationError):
        raise EnrollmentError(
            "中心返回的登记结果不完整；请确认 client 包与 center 版本匹配"
        ) from None
    return EnrollmentGrant(
        node_id=parsed.node_id,
        client_token=parsed.client_token,
        name=parsed.name,
    )
