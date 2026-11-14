"""CSRF 统一中间件（`specs/R4-P4.md` 注 3 / 安全规则 S2）。

挂载点只有一处：`create_app` 里注册一次。**不是**逐端点装饰，也不接受
「header 存在即通过」——必须拿服务端 `csrf_hash` 做常量时间比对。

判定顺序：

1. 安全方法（GET/HEAD/OPTIONS）不校验；
2. `POST /api/v1/admin/session` 是公开登录端点，不依赖 cookie 身份，不校验
   （否则过期 cookie 会把用户锁在登录页外）；`DELETE` 注销仍要校验；
3. `Authorization: Bearer ...` 豁免（中心端 Agent 没有浏览器会话）；
4. 没有会话 cookie 时不在这里拦——交给端点返回 401（只带 header 不带 cookie
   必须被拒，但不能因为 header 存在就被当成已认证）；
5. 有有效会话 cookie 的写请求：缺 header / 错值一律 403 `E_AUTH_FORBIDDEN`。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from coglink.center.admin.sessions import (
    COOKIE_NAME,
    SESSION_SIGNATURE_COOKIE,
    SessionSigner,
    SessionStore,
    constant_time_hash_match,
    is_bearer_authorization,
)
from coglink.center.http import error_response, request_id_of
from coglink.common.errors import CogLinkError
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import ADMIN_SESSION_PATH

__all__ = ["install_csrf_middleware"]

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

CSRF_FAILED_MESSAGE = "CSRF 校验失败"
CSRF_FAILED_HINT = "cookie 鉴权的写请求必须在配置的头（默认 X-CSRF-Token）里带登录响应的 csrf_token"


def install_csrf_middleware(
    app: FastAPI, *, sessions: SessionStore, signer: SessionSigner, header_name: str
) -> None:
    """在 app 上注册唯一的 CSRF 中间件。"""

    @app.middleware("http")
    async def _csrf_guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method.upper() in SAFE_METHODS:
            return await call_next(request)
        if request.method.upper() == "POST" and request.url.path == ADMIN_SESSION_PATH:
            return await call_next(request)
        if is_bearer_authorization(request.headers.get("authorization")):
            return await call_next(request)

        session_id = request.cookies.get(COOKIE_NAME)
        signature = request.cookies.get(SESSION_SIGNATURE_COOKIE)
        if not session_id or not signer.verify(session_id, signature):
            return await call_next(request)

        record = await sessions.load(session_id)
        if record is None:
            return await call_next(request)

        provided = request.headers.get(header_name)
        if provided is None or not constant_time_hash_match(record.csrf_hash, provided):
            return error_response(
                CogLinkError(
                    ErrorCode.E_AUTH_FORBIDDEN,
                    CSRF_FAILED_MESSAGE,
                    hint=CSRF_FAILED_HINT,
                ),
                request_id=request_id_of(request),
            )
        return await call_next(request)
