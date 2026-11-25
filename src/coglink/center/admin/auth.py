"""Admin 鉴权：Bearer token 与浏览器会话（`04` §7.1/§7.4，`specs/R4-P4.md` 注 5/注 12b）。

两种凭据互不通用，但都收敛到同一个 `AdminPrincipal`：

- `Authorization: Bearer <token>`：库里只存**加盐哈希**与 `prefix`（前 8 字符）。
  先按前缀取候选行，再逐条用 argon2 恒定时间校验；查不到 / 已吊销 / 过期 / 禁用 → 401。
- 浏览器 cookie：`admin_session` 里存会话指纹，`SessionStore.load` 负责过期与用户禁用判定。

角色判断**只在服务端**（注 9）：`require_admin` / `require_admin_request` 对非 admin 一律
403，不靠前端隐藏按钮。

三条边界：

- 查不到 / 已吊销 / `enabled=0` / 已过期 → 401，**不区分**原因（不给令牌枚举器）；
- 角色不是 `admin` → 403（`04` §7.4：`operator` 只读，不得降级放行）；
- Bearer 校验走 argon2；cookie 会话走 SHA-256 指纹 + 常量时间比较。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field

from fastapi import Request

from coglink.center.admin.sessions import (
    COOKIE_NAME,
    SESSION_SIGNATURE_COOKIE,
    SessionRecord,
    SessionSigner,
    SessionStore,
    is_bearer_authorization,
)
from coglink.common.credentials import verify_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import parse_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.admin import AdminRole
from coglink.protocol.errors import ErrorCode

__all__ = [
    "ADMIN_ROLES",
    "ALL_ADMIN_ROLES",
    "AdminAuthenticator",
    "AdminPrincipal",
    "BEARER_SCHEME",
    "OPERATOR_ROLES",
    "forbidden_error",
]

BEARER_SCHEME = "bearer"

#: 同一令牌的 `last_used_at` 最多每 60 秒写一次；鉴权本身不受节流影响。
LAST_USED_WRITE_INTERVAL_SECONDS = 60.0

UNAUTHORIZED_MESSAGE = "管理员凭据无效"
UNAUTHORIZED_HINT = (
    "在 Authorization 头里带 `Bearer <admin token>`；令牌由管理端签发，页面会话不适用于本接口"
)
FORBIDDEN_MESSAGE = "当前角色无权执行该操作"
FORBIDDEN_HINT = "设备重置 / 清理 / 恢复仅 admin 可调；operator 只读"

#: 读面：三种角色都能看（viewer 只读、不可读草稿是 KB 面的细分，见注 9）。
ALL_ADMIN_ROLES: frozenset[AdminRole] = frozenset(
    {AdminRole.VIEWER, AdminRole.OPERATOR, AdminRole.ADMIN}
)
#: 写面：取消任务、断开会话（`04` §7.4「operator = viewer + 取消任务、断开会话」）。
OPERATOR_ROLES: frozenset[AdminRole] = frozenset({AdminRole.OPERATOR, AdminRole.ADMIN})
#: 设备重置 / 清理 / 恢复：仅 admin（ADMIN-016）。
ADMIN_ROLES: frozenset[AdminRole] = frozenset({AdminRole.ADMIN})


@dataclass(frozen=True, slots=True)
class AdminPrincipal:
    """一次成功的 admin 鉴权结果。

    `token_id` 保留原名供既有调用点使用：Bearer 时是 `admin_token.token_id`，
    会话时是 `admin_user.user_id`。`actor_type` 决定审计的 `actor_type` 列。
    """

    token_id: str
    role: AdminRole
    actor_type: str = "token"
    username: str | None = None
    session: SessionRecord | None = field(default=None, compare=False)


def _bearer_token(authorization: str | None) -> str | None:
    """从 `Authorization: Bearer xxx` 里取令牌；格式不对返回 None（按未认证处理）。"""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.strip().lower() != BEARER_SCHEME:
        return None
    token = value.strip()
    return token or None


def _unauthorized() -> CogLinkError:
    return CogLinkError(ErrorCode.E_AUTH_UNAUTHORIZED, UNAUTHORIZED_MESSAGE, hint=UNAUTHORIZED_HINT)


def _forbidden() -> CogLinkError:
    return CogLinkError(ErrorCode.E_AUTH_FORBIDDEN, FORBIDDEN_MESSAGE, hint=FORBIDDEN_HINT)


def forbidden_error() -> CogLinkError:
    """公开的角色拒绝异常：路由层需要在抛出前先写审计（注 10「403 必写」）。"""
    return _forbidden()


class AdminAuthenticator:
    def __init__(self, writer: SingleWriter, *, signer: SessionSigner) -> None:
        self._writer = writer
        self._signer = signer
        self._last_used_written: dict[str, float] = {}

    # ------------------------------------------------------------------ Bearer

    async def require_admin(self, authorization: str | None) -> AdminPrincipal:
        """校验 Bearer 并要求 `role=admin`；失败抛 401 / 403 的 `CogLinkError`。"""
        principal = await self._principal_from_token(authorization)
        if principal.role is not AdminRole.ADMIN:
            raise _forbidden()
        return principal

    async def _principal_from_token(self, authorization: str | None) -> AdminPrincipal:
        token = _bearer_token(authorization)
        if token is None:
            raise _unauthorized()

        # 只按前缀取候选，再用加盐哈希逐条常量时间校验。不能按 token_hash 直接查：
        # argon2 的盐使同一个 token 每次哈希不同，哈希本身不可检索。
        rows = await self._writer.fetch_all(
            "SELECT token_id, role, token_hash, revoked_at, expires_at FROM admin_token"
            " WHERE prefix = ? AND enabled = 1",
            (token[:8],),
        )
        matched: sqlite3.Row | None = None
        for row in rows:
            if verify_secret(str(row["token_hash"]), token):
                matched = row
                break
        if matched is None:
            raise _unauthorized()

        token_id = str(matched["token_id"])
        role = AdminRole(str(matched["role"]))
        revoked_at = matched["revoked_at"]
        expires_at = matched["expires_at"]
        if revoked_at is not None:
            raise _unauthorized()
        if expires_at is not None and parse_rfc3339(str(expires_at)) <= utc_now():
            raise _unauthorized()

        now = time.monotonic()
        last_written = self._last_used_written.get(token_id)
        if last_written is None or now - last_written >= LAST_USED_WRITE_INTERVAL_SECONDS:
            await self._writer.execute(
                "UPDATE admin_token SET last_used_at = ? WHERE token_id = ?",
                (utc_now_rfc3339(), token_id),
            )
            self._last_used_written[token_id] = now
        return AdminPrincipal(token_id=token_id, role=role, actor_type="token")

    # ----------------------------------------------------------------- 会话

    async def _principal_from_session(self, session: SessionRecord) -> AdminPrincipal:
        return AdminPrincipal(
            token_id=session.user_id,
            role=AdminRole(session.role),
            actor_type="user",
            username=session.username,
            session=session,
        )

    async def require_authenticated_request(
        self, request: Request, sessions: SessionStore
    ) -> AdminPrincipal:
        """Bearer 或 cookie 会话，只要求已认证（`/me`、注销用）。"""
        authorization = request.headers.get("authorization")
        if is_bearer_authorization(authorization):
            return await self._principal_from_token(authorization)

        session_id = request.cookies.get(COOKIE_NAME)
        signature = request.cookies.get(SESSION_SIGNATURE_COOKIE)
        if session_id and self._signer.verify(session_id, signature):
            record = await sessions.load(session_id)
            if record is not None:
                return await self._principal_from_session(record)
        raise _unauthorized()

    async def require_admin_request(
        self, request: Request, sessions: SessionStore
    ) -> AdminPrincipal:
        """Bearer 或 cookie 会话，并要求 `role=admin`。"""
        principal = await self.require_authenticated_request(request, sessions)
        if principal.role is not AdminRole.ADMIN:
            raise _forbidden()
        return principal
