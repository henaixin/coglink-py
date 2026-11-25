"""会话与 CSRF 的服务端存储（`04` §7.1、`specs/R4-P4.md` 注 3/注 12b）。

三件事，全部由这里收口，路由层不自己拼 SQL：

1. 会话 ID 是 **256 位随机**（`secrets.token_urlsafe(32)`，43 个 base64url 字符），
   不是 ULID；库里只存 SHA-256 指纹（`session_hash` 是主键，必须可按值查找）。
2. 登录成功必须换新会话；旧会话在同一事务里删除。
3. CSRF 令牌同样是 256 位随机，库里只存 `csrf_hash`；校验用 `hmac.compare_digest`
   做常量时间比较，**不**判断「header 存在即通过」。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from coglink.common.db import SingleWriter
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now

__all__ = [
    "COOKIE_NAME",
    "CSRF_COOKIE_NAME",
    "CSRF_HEADER_DEFAULT",
    "IssuedSession",
    "SESSION_SIGNATURE_COOKIE",
    "SessionRecord",
    "SessionSigner",
    "SessionStore",
    "constant_time_hash_match",
    "digest",
    "is_bearer_authorization",
    "new_csrf_token",
    "new_session_id",
]

#: 浏览器会话 cookie 名。页面与 API 同进程，不需要加域名前缀。
COOKIE_NAME = "coglink_admin_session"

#: 会话 cookie 的 HMAC 随同下发。主 cookie 仍保持 256 位随机会话 ID 原样（S1），
#: 签名单独一个 cookie：换机只搬三个 `.db`、没有旧 `secret_key` 时签名校验失败，
#: 旧浏览器会话立即失效（DB-008）；归档 `/etc/coglink` 后签名密钥一起回来，会话继续有效。
SESSION_SIGNATURE_COOKIE = "coglink_admin_session_sig"

#: 页面表单要携带的 CSRF 明文。服务端仍只存 `csrf_hash` 并做常量时间比对；
#: 这个 cookie 只用于服务端渲染隐藏字段（浏览器无法给 HTML 表单加自定义头）。
#: 保持 HttpOnly：页面在服务端读取它，XSS 也拿不到；跨站请求带得上 cookie 但读不到值。
CSRF_COOKIE_NAME = "coglink_admin_csrf"

#: `11` §2.2 的默认 CSRF 头名；实际使用 `config.security.csrf_header`。
CSRF_HEADER_DEFAULT = "X-CSRF-Token"

#: 32 字节 = 256 位。
SESSION_BYTES = 32


def digest(value: str) -> str:
    """按值查找用的哈希（会话 / CSRF 都是高熵随机值，不需要加盐）。"""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_session_id() -> str:
    return secrets.token_urlsafe(SESSION_BYTES)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(SESSION_BYTES)


class SessionSigner:
    """用 `/etc/coglink/secret_key` 给会话 ID 做 HMAC-SHA256（`08` §九）。"""

    def __init__(self, secret_key: bytes) -> None:
        self._key = hmac.new(secret_key, b"coglink.admin.session", hashlib.sha256).digest()

    def sign(self, session_id: str) -> str:
        return hmac.new(self._key, session_id.encode("utf-8"), hashlib.sha256).hexdigest()

    def verify(self, session_id: str, signature: str | None) -> bool:
        if not session_id or not signature:
            return False
        return hmac.compare_digest(self.sign(session_id), signature)


def constant_time_hash_match(stored_hash: str, candidate: str) -> bool:
    """把候选值编成同样的指纹后做常量时间比较。

    不直接比较明文：库里只有 `csrf_hash`，候选值也要先过同一个指纹函数。
    `compare_digest` 对 ASCII 字符串是常量时间的。
    """
    if not stored_hash or not candidate:
        return False
    return hmac.compare_digest(stored_hash, digest(candidate))


def is_bearer_authorization(authorization: str | None) -> bool:
    """是否带 `Authorization: Bearer ...`（只判 scheme，校验由鉴权层做）。"""
    if not authorization:
        return False
    scheme, _, value = authorization.partition(" ")
    return scheme.strip().lower() == "bearer" and bool(value.strip())


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """一次有效的 cookie 会话。`role` 来自 `admin_user`，不由请求参数决定。"""

    session_hash: str
    user_id: str
    username: str
    role: str
    csrf_hash: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """签发结果：明文只在这里出现一次，调用方负责写 cookie / 回响应。"""

    session_id: str
    csrf_token: str
    expires_at: str


class SessionStore:
    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    async def issue(
        self,
        user_id: str,
        *,
        ttl_hours: int,
        ip: str | None,
        user_agent: str | None,
        replace_session_id: str | None = None,
        before_commit: Callable[[sqlite3.Connection], None] | None = None,
    ) -> IssuedSession:
        """签发新会话；`replace_session_id` 非空时在同一事务里删掉旧会话（登录轮换）。"""
        session_id = new_session_id()
        csrf_token = new_csrf_token()
        now = utc_now()
        expires_at = to_rfc3339(now + timedelta(hours=ttl_hours))
        session_hash = digest(session_id)
        csrf_hash = digest(csrf_token)

        def work(conn: sqlite3.Connection) -> None:
            if replace_session_id is not None:
                conn.execute(
                    "DELETE FROM admin_session WHERE session_hash = ?",
                    (digest(replace_session_id),),
                )
            conn.execute(
                "INSERT INTO admin_session (session_hash, user_id, csrf_hash, created_at,"
                " expires_at, last_seen_at, ip, user_agent)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_hash,
                    user_id,
                    csrf_hash,
                    to_rfc3339(now),
                    expires_at,
                    to_rfc3339(now),
                    ip,
                    user_agent,
                ),
            )
            if before_commit is not None:
                before_commit(conn)

        await self._writer.transaction(work)
        return IssuedSession(session_id=session_id, csrf_token=csrf_token, expires_at=expires_at)

    async def load(self, session_id: str) -> SessionRecord | None:
        """按 cookie 明文查会话；过期、用户被禁用、记录不存在一律返回 `None`。"""
        row = await self._writer.fetch_one(
            "SELECT s.session_hash, s.user_id, s.csrf_hash, s.expires_at,"
            " u.username, u.role, u.enabled"
            " FROM admin_session s JOIN admin_user u ON u.user_id = s.user_id"
            " WHERE s.session_hash = ?",
            (digest(session_id),),
        )
        if row is None:
            return None
        if int(row["enabled"]) != 1:
            return None
        if parse_rfc3339(str(row["expires_at"])) <= utc_now():
            return None
        return SessionRecord(
            session_hash=str(row["session_hash"]),
            user_id=str(row["user_id"]),
            username=str(row["username"]),
            role=str(row["role"]),
            csrf_hash=str(row["csrf_hash"]),
            expires_at=str(row["expires_at"]),
        )

    async def delete(self, session_id: str) -> None:
        await self._writer.execute(
            "DELETE FROM admin_session WHERE session_hash = ?", (digest(session_id),)
        )
