"""登录、锁定与当前用户（`04` §7.1、`specs/R4-P4.md` 注 6 与安全规则 S3）。

登录失败的三条硬要求：

1. **不区分原因**：用户不存在、密码错、用户被禁用，对外都是同一个
   `E_AUTH_UNAUTHORIZED` + 同一句文案；用户不存在时也跑一次 argon2 校验，避免用
   响应时间枚举账号。
2. **按用户名锁 5 次 / 300 秒**：达到阈值后的尝试返回 `E_RATE_LIMITED`
   （`SEC-010` 的「速率限制」），锁定期间即使密码正确也不放行。
3. **每次失败都写审计**：锁定记录的写入与审计在同一事务里（S5）；审计 `detail_json`
   含 `reason` / `target` / `source_ip` / `request_id`，并按值脱敏。

成功登录才签发新会话，且旧会话在同一事务里删除（S1：登录成功后必须换新）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import timedelta

from coglink.center.admin.audit import (
    ACTION_LOGIN_FAILED,
    ACTION_LOGIN_SUCCEEDED,
    ACTION_LOGOUT,
    RESOURCE_ADMIN_SESSION,
    AdminAudit,
)
from coglink.center.admin.sessions import SessionStore, digest
from coglink.common.credentials import hash_secret, verify_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.errors import ErrorCode

__all__ = ["AdminUser", "LoginResult", "LoginService", "LOGIN_FAILED_MESSAGE"]

LOGIN_FAILED_MESSAGE = "用户名或密码不正确"
LOGIN_FAILED_HINT = "凭据错误或账号已锁定；请联系管理员解锁，或稍后重试"
LOCKED_MESSAGE = "登录尝试过于频繁，账号已临时锁定"
LOCKED_HINT = "按用户名锁定 300 秒；管理员可执行 `coglink-center admin unlock <user>` 立即解锁"
USER_AGENT_SUMMARY_LENGTH = 200

#: 用户不存在时用来「陪跑」的哈希：让两条路径都付出一次 argon2 校验的成本。
_DUMMY_HASH: str | None = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_secret("coglink-dummy-password-not-a-secret")
    return _DUMMY_HASH


@dataclass(frozen=True, slots=True)
class AdminUser:
    user_id: str
    username: str
    password_hash: str
    role: str
    enabled: int


@dataclass(frozen=True, slots=True)
class LoginResult:
    user_id: str
    username: str
    role: str
    session_id: str
    csrf_token: str
    expires_at: str


class LoginService:
    def __init__(
        self,
        writer: SingleWriter,
        *,
        sessions: SessionStore,
        audit: AdminAudit,
        session_hours: int,
        max_attempts: int,
        window_seconds: int,
    ) -> None:
        self._writer = writer
        self._sessions = sessions
        self._audit = audit
        self._session_hours = session_hours
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds

    async def login(
        self,
        username: str,
        password: str,
        *,
        request_id: str,
        ip: str | None,
        user_agent: str | None,
        old_session_id: str | None,
    ) -> LoginResult:
        now = utc_now()
        lock = await self._load_lock(username)
        if lock is not None and lock["locked_until"] is not None:
            locked_until = parse_rfc3339(str(lock["locked_until"]))
            if locked_until > now:
                await self._record_failure(username, request_id=request_id, ip=ip, reason="locked")
                retry_ms = max(0, int((locked_until - now).total_seconds() * 1000))
                raise CogLinkError(
                    ErrorCode.E_RATE_LIMITED,
                    LOCKED_MESSAGE,
                    hint=LOCKED_HINT,
                    details={"retry_after_ms": retry_ms},
                )

        user = await self._load_user(username)
        candidate_hash = user.password_hash if user is not None else _dummy_hash()
        password_ok = verify_secret(candidate_hash, password)
        if user is None or int(user.enabled) != 1 or not password_ok:
            await self._record_failure(
                username, request_id=request_id, ip=ip, reason="invalid_credentials"
            )
            raise CogLinkError(
                ErrorCode.E_AUTH_UNAUTHORIZED, LOGIN_FAILED_MESSAGE, hint=LOGIN_FAILED_HINT
            )

        issued = await self._sessions.issue(
            user.user_id,
            ttl_hours=self._session_hours,
            ip=ip,
            user_agent=user_agent,
            replace_session_id=old_session_id,
            before_commit=lambda conn: self._record_success(
                conn,
                user,
                username=username,
                request_id=request_id,
                ip=ip,
                user_agent=user_agent,
            ),
        )
        return LoginResult(
            user_id=user.user_id,
            username=user.username,
            role=user.role,
            session_id=issued.session_id,
            csrf_token=issued.csrf_token,
            expires_at=issued.expires_at,
        )

    async def _load_user(self, username: str) -> AdminUser | None:
        row = await self._writer.fetch_one(
            "SELECT user_id, username, password_hash, role, enabled FROM admin_user"
            " WHERE username = ?",
            (username,),
        )
        if row is None:
            return None
        return AdminUser(
            user_id=str(row["user_id"]),
            username=str(row["username"]),
            password_hash=str(row["password_hash"]),
            role=str(row["role"]),
            enabled=int(row["enabled"]),
        )

    async def _load_lock(self, username: str) -> sqlite3.Row | None:
        return await self._writer.fetch_one(
            "SELECT failure_count, window_started_at, locked_until, last_failed_at"
            " FROM admin_login_lock WHERE username = ?",
            (username,),
        )

    async def _record_failure(
        self, username: str, *, request_id: str, ip: str | None, reason: str
    ) -> None:
        """失败计数、锁定与审计在**同一个事务**里完成。"""
        now = utc_now()
        now_text = to_rfc3339(now)
        window = timedelta(seconds=self._window_seconds)
        actor_id = username[:128]

        def work(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT failure_count, window_started_at, locked_until FROM admin_login_lock"
                " WHERE username = ?",
                (username,),
            ).fetchone()
            count = 1
            window_started = now_text
            locked_until: str | None = None
            if row is not None:
                started = parse_rfc3339(str(row["window_started_at"]))
                existing_lock = None if row["locked_until"] is None else str(row["locked_until"])
                if existing_lock is not None and parse_rfc3339(existing_lock) > now:
                    # 已经在锁定期内：不再累加，只留审计。
                    count = int(row["failure_count"])
                    window_started = str(row["window_started_at"])
                    locked_until = existing_lock
                elif now - started < window:
                    count = int(row["failure_count"]) + 1
                    window_started = str(row["window_started_at"])
                # 窗口已过期：计数从 1 重新开始，旧的 locked_until 一并清掉。
            if count >= self._max_attempts and reason != "locked":
                locked_until = to_rfc3339(now + window)

            conn.execute(
                "INSERT INTO admin_login_lock (username, failure_count, window_started_at,"
                " locked_until, last_failed_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(username) DO UPDATE SET failure_count = excluded.failure_count,"
                " window_started_at = excluded.window_started_at,"
                " locked_until = excluded.locked_until, last_failed_at = excluded.last_failed_at",
                (username, count, window_started, locked_until, now_text),
            )
            self._audit.insert(
                conn,
                actor_type="user",
                actor_id=actor_id,
                action=ACTION_LOGIN_FAILED,
                request_id=request_id,
                ip=ip,
                result="error",
                resource_type=RESOURCE_ADMIN_SESSION,
                resource_id=None,
                detail={
                    "reason": reason,
                    "target": username,
                    "source_ip": ip,
                    "request_id": request_id,
                },
                error_code=str(
                    ErrorCode.E_RATE_LIMITED
                    if reason == "locked"
                    else ErrorCode.E_AUTH_UNAUTHORIZED
                ),
            )

        await self._writer.transaction(work)

    def _record_success(
        self,
        conn: sqlite3.Connection,
        user: AdminUser,
        *,
        username: str,
        request_id: str,
        ip: str | None,
        user_agent: str | None,
    ) -> None:
        """在 `SessionStore.issue` 的同一事务里清锁、更新登录时间并写成功审计。"""
        conn.execute("DELETE FROM admin_login_lock WHERE username = ?", (username,))
        conn.execute(
            "UPDATE admin_user SET last_login_at = ? WHERE user_id = ?",
            (utc_now_rfc3339(), user.user_id),
        )
        self._audit.insert(
            conn,
            actor_type="user",
            actor_id=user.user_id,
            action=ACTION_LOGIN_SUCCEEDED,
            request_id=request_id,
            ip=ip,
            result="ok",
            resource_type=RESOURCE_ADMIN_SESSION,
            resource_id=None,
            detail={
                "reason": "login_succeeded",
                "target": username,
                "source_ip": ip,
                "request_id": request_id,
                "role": user.role,
                "user_agent": (
                    None if user_agent is None else user_agent[:USER_AGENT_SUMMARY_LENGTH]
                ),
            },
        )

    async def logout(
        self,
        session_id: str,
        *,
        user_id: str,
        request_id: str,
        ip: str | None,
    ) -> None:
        """删除会话并写审计；两步在同一事务里。"""

        def work(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM admin_session WHERE session_hash = ?", (digest(session_id),))
            self._audit.insert(
                conn,
                actor_type="user",
                actor_id=user_id,
                action=ACTION_LOGOUT,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_type=RESOURCE_ADMIN_SESSION,
                resource_id=None,
                detail={
                    "reason": "logout",
                    "target": "self",
                    "source_ip": ip,
                    "request_id": request_id,
                },
            )

        await self._writer.transaction(work)
