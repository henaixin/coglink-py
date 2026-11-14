"""Admin 路由的统一角色门（`04` §7.4、`specs/R4-P4.md` 注 9/注 10）。

只做两件事：

1. 认证（Bearer 或 cookie 会话）——失败直接 401，无法识别操作者所以不写审计；
2. 角色检查——失败先写一条 `result=error` 的审计，再抛 403。

把「403 也要落审计」收在一处，避免每条路由自己记得。业务写成功后由各服务写
`result=ok` 的审计；这里只负责拒绝路径。
"""

from __future__ import annotations

from collections.abc import Collection

from fastapi import Request

from coglink.center.admin.audit import AdminAudit
from coglink.center.admin.auth import (
    AdminAuthenticator,
    AdminPrincipal,
    forbidden_error,
)
from coglink.center.admin.sessions import SessionStore
from coglink.center.http import request_id_of
from coglink.protocol.admin import AdminRole
from coglink.protocol.errors import ErrorCode

__all__ = ["AdminGate", "client_ip"]


def client_ip(request: Request) -> str | None:
    return None if request.client is None else request.client.host


class AdminGate:
    def __init__(
        self,
        *,
        authenticator: AdminAuthenticator,
        sessions: SessionStore,
        audit: AdminAudit,
    ) -> None:
        self._authenticator = authenticator
        self._sessions = sessions
        self._audit = audit

    async def require(
        self,
        request: Request,
        roles: Collection[AdminRole],
        *,
        action: str,
        resource_id: str | None = None,
        detail: dict[str, object] | None = None,
    ) -> AdminPrincipal:
        """认证并检查角色；非允许角色写 403 审计后抛 `E_AUTH_FORBIDDEN`。"""
        principal = await self._authenticator.require_authenticated_request(request, self._sessions)
        if principal.role not in roles:
            await self._audit.record(
                action=action,
                actor=principal,
                request_id=request_id_of(request),
                ip=client_ip(request),
                result="error",
                resource_id=resource_id,
                detail={"reason": "role_denied", **(detail or {})},
                error_code=str(ErrorCode.E_AUTH_FORBIDDEN),
            )
            raise forbidden_error()
        return principal
