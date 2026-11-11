"""Admin Bearer 校验（`04` §7.1/§7.4，本轮只做「读 `admin_token` 校验角色」）。

**只校验、不签发**：登录页、`POST /api/v1/admin/session`、令牌签发与 CSRF 都属 P4-01
（`specs/R1-P0P1.md` §1 的冻结口径）。本轮能做的只有一件事——把 `Authorization: Bearer`
换成一行 `admin_token` 记录，并按 `role` 决定能不能调 `reset`/`restore`/`purge`。

三条边界：

- 查不到 / 已吊销 / `enabled=0` → 401，**不区分**这几种原因（不给令牌枚举器）；
- 角色不是 `admin` → 403（`04` §7.4：`operator` 只读，不得降级放行）；
- 令牌只以 `token_hash` 存储，且必须能**按值查找**，所以用无盐 SHA-256 指纹
  （与 enroll 批次同口径）。
"""

from __future__ import annotations

from dataclasses import dataclass

from coglink.common.credentials import fingerprint_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.admin import AdminRole
from coglink.protocol.errors import ErrorCode

__all__ = ["AdminAuthenticator", "AdminPrincipal", "BEARER_SCHEME"]

BEARER_SCHEME = "bearer"

UNAUTHORIZED_MESSAGE = "管理员凭据无效"
UNAUTHORIZED_HINT = (
    "在 Authorization 头里带 `Bearer <admin token>`；令牌由管理端签发，页面会话不适用于本接口"
)
FORBIDDEN_MESSAGE = "当前角色无权执行该操作"
FORBIDDEN_HINT = "设备重置 / 清理 / 恢复仅 admin 可调；operator 只读"


@dataclass(frozen=True, slots=True)
class AdminPrincipal:
    """一次成功的 admin 鉴权结果。`token_id` 进审计的 `actor_id`，`role` 决定授权。"""

    token_id: str
    role: AdminRole


def _bearer_token(authorization: str | None) -> str | None:
    """从 `Authorization: Bearer xxx` 里取令牌；格式不对返回 None（按未认证处理）。"""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.strip().lower() != BEARER_SCHEME:
        return None
    token = value.strip()
    return token or None


class AdminAuthenticator:
    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    async def require_admin(self, authorization: str | None) -> AdminPrincipal:
        """校验 Bearer 并要求 `role=admin`；失败抛 401 / 403 的 `CogLinkError`。"""
        token = _bearer_token(authorization)
        if token is None:
            raise CogLinkError(
                ErrorCode.E_AUTH_UNAUTHORIZED, UNAUTHORIZED_MESSAGE, hint=UNAUTHORIZED_HINT
            )

        row = await self._writer.fetch_one(
            "SELECT token_id, role, revoked_at FROM admin_token"
            " WHERE token_hash = ? AND enabled = 1",
            (fingerprint_secret(token),),
        )
        if row is None or row["revoked_at"] is not None:
            raise CogLinkError(
                ErrorCode.E_AUTH_UNAUTHORIZED, UNAUTHORIZED_MESSAGE, hint=UNAUTHORIZED_HINT
            )

        principal = AdminPrincipal(token_id=str(row["token_id"]), role=AdminRole(str(row["role"])))
        if principal.role is not AdminRole.ADMIN:
            raise CogLinkError(ErrorCode.E_AUTH_FORBIDDEN, FORBIDDEN_MESSAGE, hint=FORBIDDEN_HINT)

        await self._writer.execute(
            "UPDATE admin_token SET last_used_at = ? WHERE token_id = ?",
            (utc_now_rfc3339(), principal.token_id),
        )
        return principal
