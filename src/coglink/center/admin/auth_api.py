"""认证与令牌路由（`04` §7.1、`specs/R4-P4.md` P4-01）。

六条路由，全部按 `04` 的路径常量注册：

- `POST /api/v1/admin/session`：用户名密码登录，设置会话 cookie 并返回 CSRF token；
- `DELETE /api/v1/admin/session`：注销（CSRF 由统一中间件校验）；
- `GET /api/v1/admin/me`：当前用户、角色与 CSRF 状态；
- `GET /api/v1/admin/tokens`：列出 token（只显示前缀与元数据）；
- `POST /api/v1/admin/tokens`：签发 token，明文只返回一次；
- `DELETE /api/v1/admin/tokens/{token_id}`：撤销 token（立即 401）。

认证只认两种凭据：Bearer 与 cookie 会话。角色判断在服务端，不靠页面隐藏按钮。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from coglink.center.admin.audit import ACTION_TOKEN_CREATE, ACTION_TOKEN_REVOKE
from coglink.center.admin.auth import ADMIN_ROLES, AdminAuthenticator
from coglink.center.admin.gate import AdminGate
from coglink.center.admin.login import LoginService
from coglink.center.admin.sessions import (
    COOKIE_NAME,
    CSRF_COOKIE_NAME,
    SESSION_SIGNATURE_COOKIE,
    SessionSigner,
    SessionStore,
)
from coglink.center.admin.tokens import AdminTokenService
from coglink.center.http import (
    error_response,
    json_response,
    params_error,
    read_json_object,
    request_id_of,
)
from coglink.common.errors import CogLinkError
from coglink.protocol.admin import AdminLoginRequest, AdminTokenCreateRequest
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    ADMIN_ME_PATH,
    ADMIN_SESSION_PATH,
    ADMIN_TOKEN_DETAIL_PATH,
    ADMIN_TOKENS_PATH,
)

__all__ = ["build_auth_router"]


def _client_ip(request: Request) -> str | None:
    return None if request.client is None else request.client.host


def _user_agent(request: Request) -> str | None:
    return request.headers.get("user-agent")


def _origin_tuple(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host.lower(), port


def _request_origin(request: Request, *, trust_proxy: bool) -> tuple[str, str, int] | None:
    scheme = request.url.scheme
    host = request.headers.get("host", request.url.netloc)
    if trust_proxy:
        scheme = request.headers.get("x-forwarded-proto", scheme).split(",")[0].strip() or scheme
        host = request.headers.get("x-forwarded-host", host).split(",")[0].strip() or host
    return _origin_tuple(f"{scheme}://{host}")


def _same_origin_login(request: Request, *, trust_proxy: bool) -> bool:
    """浏览器登录必须同源；没有 Origin/Referer 的非浏览器客户端继续允许。"""
    expected = _request_origin(request, trust_proxy=trust_proxy)
    if expected is None:
        return False
    candidate = request.headers.get("origin")
    if candidate is None:
        candidate = request.headers.get("referer")
    if candidate is None:
        return True
    return _origin_tuple(candidate) == expected


def _request_is_https(request: Request, *, trust_proxy: bool) -> bool:
    """cookie 的 `Secure` 必须与真实协议一致，否则明文部署下浏览器根本不回传会话。"""
    if request.url.scheme == "https":
        return True
    if trust_proxy:
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def _set_session_cookie(
    response: JSONResponse,
    session_id: str,
    csrf_token: str,
    *,
    signer: SessionSigner,
    session_hours: int,
    secure: bool,
) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=session_id,
        max_age=session_hours * 3600,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=SESSION_SIGNATURE_COOKIE,
        value=signer.sign(session_id),
        max_age=session_hours * 3600,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=session_hours * 3600,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response: JSONResponse, *, secure: bool) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/", httponly=True, secure=secure, samesite="lax")
    response.delete_cookie(
        key=SESSION_SIGNATURE_COOKIE, path="/", httponly=True, secure=secure, samesite="lax"
    )
    response.delete_cookie(
        key=CSRF_COOKIE_NAME, path="/", httponly=True, secure=secure, samesite="lax"
    )


def build_auth_router(
    *,
    gate: AdminGate,
    authenticator: AdminAuthenticator,
    sessions: SessionStore,
    login_service: LoginService,
    tokens: AdminTokenService,
    signer: SessionSigner,
    session_hours: int,
    csrf_header: str,
    trust_proxy: bool = False,
) -> APIRouter:
    router = APIRouter()

    @router.post(ADMIN_SESSION_PATH)
    async def login(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            if not _same_origin_login(request, trust_proxy=trust_proxy):
                raise CogLinkError(
                    ErrorCode.E_AUTH_FORBIDDEN,
                    "登录来源校验失败",
                    hint="请从 center 的同源登录页提交；非浏览器客户端不要发送 Origin/Referer",
                )
            body = await read_json_object(request)
            parsed = AdminLoginRequest.model_validate(body)
            old_session_id = request.cookies.get(COOKIE_NAME)
            old_signature = request.cookies.get(SESSION_SIGNATURE_COOKIE)
            result = await login_service.login(
                parsed.username,
                parsed.password,
                request_id=request_id,
                ip=_client_ip(request),
                user_agent=_user_agent(request),
                old_session_id=(
                    old_session_id
                    if old_session_id and signer.verify(old_session_id, old_signature)
                    else None
                ),
            )
            response = json_response(
                {
                    "user": {
                        "user_id": result.user_id,
                        "username": result.username,
                        "role": result.role,
                    },
                    "csrf_token": result.csrf_token,
                    "expires_at": result.expires_at,
                },
                status_code=200,
                request_id=request_id,
            )
            _set_session_cookie(
                response,
                result.session_id,
                result.csrf_token,
                signer=signer,
                session_hours=session_hours,
                secure=_request_is_https(request, trust_proxy=trust_proxy),
            )
            return response
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.delete(ADMIN_SESSION_PATH)
    async def logout(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            principal = await authenticator.require_authenticated_request(request, sessions)
            session_id = request.cookies.get(COOKIE_NAME)
            if principal.session is None or not session_id:
                raise CogLinkError(
                    ErrorCode.E_AUTH_FORBIDDEN,
                    "仅浏览器会话可以注销",
                    hint="Bearer token 请用 DELETE /api/v1/admin/tokens/{token_id} 撤销",
                )
            await login_service.logout(
                session_id,
                user_id=principal.token_id,
                request_id=request_id,
                ip=_client_ip(request),
            )
            response = json_response({"ok": True}, status_code=200, request_id=request_id)
            _clear_session_cookie(
                response, secure=_request_is_https(request, trust_proxy=trust_proxy)
            )
            return response
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_ME_PATH)
    async def me(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            principal = await authenticator.require_authenticated_request(request, sessions)
            return json_response(
                {
                    "user_id": principal.token_id,
                    "username": principal.username,
                    "role": str(principal.role),
                    "actor_type": principal.actor_type,
                    "csrf_required": principal.session is not None,
                    "csrf_header": csrf_header,
                },
                status_code=200,
                request_id=request_id,
            )
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_TOKENS_PATH)
    async def list_tokens(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ADMIN_ROLES, action="admin.token.list")
            payload = await tokens.list_tokens()
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_TOKENS_PATH)
    async def create_token(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(request, ADMIN_ROLES, action=ACTION_TOKEN_CREATE)
            body = await read_json_object(request)
            parsed = AdminTokenCreateRequest.model_validate(body)
            payload = await tokens.create(
                name=parsed.name,
                role=str(parsed.role),
                ttl_days=parsed.ttl_days,
                actor=actor,
                request_id=request_id,
                ip=_client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.delete(ADMIN_TOKEN_DETAIL_PATH)
    async def revoke_token(token_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(request, ADMIN_ROLES, action=ACTION_TOKEN_REVOKE)
            payload = await tokens.revoke(
                token_id,
                actor=actor,
                request_id=request_id,
                ip=_client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
