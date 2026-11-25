"""Agent token 的签发、列出与撤销（`04` §7.1、`specs/R4-P4.md` 注 5 / S4）。

三条不可让步：

1. **明文只返回一次**：创建响应的 `token` 是唯一出现明文的地方；库里只写
   加盐哈希（argon2id）与前缀（前 8 字符）。
2. **页面只显示前缀**：列表接口不返回 `token_hash`，也不返回明文。
3. **撤销立即生效**：`enabled=0` + `revoked_at=now`，同一次请求之后再用该 Bearer
   就是 401（SEC-003）。业务写与审计在同一事务里（S5）。
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import timedelta

from coglink.center.admin.audit import (
    ACTION_TOKEN_CREATE,
    ACTION_TOKEN_REVOKE,
    RESOURCE_ADMIN_TOKEN,
    AdminAudit,
)
from coglink.center.admin.auth import AdminPrincipal
from coglink.common.credentials import hash_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now
from coglink.protocol.errors import ErrorCode

__all__ = ["AdminTokenService", "TOKEN_BYTES", "TOKEN_PREFIX_LENGTH"]

#: 32 字节 = 256 位，和会话同口径；前缀取前 8 个字符。
TOKEN_BYTES = 32
TOKEN_PREFIX_LENGTH = 8


class AdminTokenService:
    def __init__(self, writer: SingleWriter, *, audit: AdminAudit, default_ttl_days: int) -> None:
        self._writer = writer
        self._audit = audit
        self._default_ttl_days = default_ttl_days

    async def create(
        self,
        *,
        name: str,
        role: str,
        ttl_days: int | None,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        token = secrets.token_urlsafe(TOKEN_BYTES)
        prefix = token[:TOKEN_PREFIX_LENGTH]
        token_id = new_ulid()
        now = utc_now()
        created_at = to_rfc3339(now)
        expires_at = to_rfc3339(
            now + timedelta(days=self._default_ttl_days if ttl_days is None else ttl_days)
        )
        token_hash = hash_secret(token)

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO admin_token (token_id, name, token_hash, role, enabled,"
                " created_at, prefix, expires_at)"
                " VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (token_id, name, token_hash, role, created_at, prefix, expires_at),
            )
            self._audit.insert(
                conn,
                actor_type=actor.actor_type,
                actor_id=actor.token_id,
                action=ACTION_TOKEN_CREATE,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_type=RESOURCE_ADMIN_TOKEN,
                resource_id=token_id,
                detail={
                    "reason": "create",
                    "target": token_id,
                    "source_ip": ip,
                    "request_id": request_id,
                    "role": role,
                    "prefix": prefix,
                },
            )

        await self._writer.transaction(work)
        return {
            "token_id": token_id,
            "name": name,
            "role": role,
            "prefix": prefix,
            "token": token,
            "created_at": created_at,
            "expires_at": expires_at,
        }

    async def list_tokens(self) -> dict[str, object]:
        rows = await self._writer.fetch_all(
            "SELECT token_id, name, role, prefix, enabled, created_at, last_used_at,"
            " expires_at, revoked_at FROM admin_token ORDER BY created_at DESC, token_id DESC"
        )
        tokens = [
            {
                "token_id": str(row["token_id"]),
                "name": str(row["name"]),
                "role": str(row["role"]),
                "prefix": "" if row["prefix"] is None else str(row["prefix"]),
                "enabled": int(row["enabled"]) == 1,
                "created_at": str(row["created_at"]),
                "last_used_at": None if row["last_used_at"] is None else str(row["last_used_at"]),
                "expires_at": None if row["expires_at"] is None else str(row["expires_at"]),
                "revoked_at": None if row["revoked_at"] is None else str(row["revoked_at"]),
            }
            for row in rows
        ]
        return {"tokens": tokens}

    async def revoke(
        self,
        token_id: str,
        *,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        now = utc_now()
        now_text = to_rfc3339(now)
        revoked_at = now_text

        def work(conn: sqlite3.Connection) -> None:
            found = conn.execute(
                "SELECT role, enabled, expires_at FROM admin_token WHERE token_id = ?",
                (token_id,),
            ).fetchone()
            if found is None:
                raise CogLinkError(
                    ErrorCode.E_NOT_FOUND,
                    "令牌不存在",
                    hint="token_id 取自 GET /api/v1/admin/tokens 的列表",
                    details={"token_id": token_id},
                )
            expires_at = found["expires_at"]
            still_valid = expires_at is None or parse_rfc3339(str(expires_at)) > now
            if str(found["role"]) == "admin" and int(found["enabled"]) == 1 and still_valid:
                active_admins = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM admin_token WHERE role = 'admin' AND enabled = 1"
                        " AND (expires_at IS NULL OR expires_at > ?)",
                        (now_text,),
                    ).fetchone()[0]
                )
                if active_admins <= 1:
                    raise CogLinkError(
                        ErrorCode.E_CONFLICT,
                        "不能撤销最后一个可用的 admin 令牌",
                        hint=(
                            "先运行 `coglink-center create-admin-token --role admin`"
                            " 签发新令牌，再撤销旧令牌"
                        ),
                        details={"token_id": token_id},
                    )
            conn.execute(
                "UPDATE admin_token SET enabled = 0, revoked_at = ? WHERE token_id = ?",
                (revoked_at, token_id),
            )
            self._audit.insert(
                conn,
                actor_type=actor.actor_type,
                actor_id=actor.token_id,
                action=ACTION_TOKEN_REVOKE,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_type=RESOURCE_ADMIN_TOKEN,
                resource_id=token_id,
                detail={
                    "reason": "revoke",
                    "target": token_id,
                    "source_ip": ip,
                    "request_id": request_id,
                },
            )

        await self._writer.transaction(work)
        return {"token_id": token_id, "revoked": True, "revoked_at": revoked_at}
