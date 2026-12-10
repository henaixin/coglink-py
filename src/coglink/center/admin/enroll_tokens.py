"""登记令牌批次的管理端点（`04` §7.3/§7.5）。

三条路由，路径逐字取自 `protocol.routes` 的 `_ADMIN_EDGE_ROUTES`（冻结表里早已登记、
此前一直「已登记未挂载」）：

- `GET    /api/v1/admin/edge/enroll-tokens`            列出批次（只给元数据与用量）；
- `POST   /api/v1/admin/edge/enroll-tokens`            签发一批，**明文只返回这一次**；
- `DELETE /api/v1/admin/edge/enroll-tokens/{enroll_id}` 吊销整批（`enabled=0`）。

口径与 agent token 一致：库里只存 SHA-256 指纹（enroll 必须按值检索，见
`common/credentials.py` 的分工说明），列表既不给哈希也不给明文；写操作限 `admin`
角色，业务写与审计同一事务（S5）。
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from coglink.center.admin.audit import (
    ACTION_ENROLL_TOKEN_CREATE,
    ACTION_ENROLL_TOKEN_REVOKE,
    RESOURCE_ENROLL_TOKEN,
    AdminAudit,
)
from coglink.center.admin.auth import ADMIN_ROLES, AdminPrincipal
from coglink.center.admin.gate import AdminGate, client_ip
from coglink.center.http import (
    error_response,
    json_response,
    params_error,
    read_json_object,
    request_id_of,
)
from coglink.common.credentials import fingerprint_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.limits import BUNDLED_TOKEN_MAX_USES
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    ADMIN_EDGE_ENROLL_TOKEN_DETAIL_PATH,
    ADMIN_EDGE_ENROLL_TOKENS_PATH,
)

__all__ = ["EnrollTokenService", "build_enroll_token_router", "new_enroll_token"]

#: 令牌形态（`05` §3.1.1）：`<purpose>-<32 hex>`，便于从日志认出用途。
TOKEN_PURPOSE = "edge_enroll"

#: 批次默认值：一次签发够用一个交付批次，365 天后自然过期，避免永久有效。
DEFAULT_EXPIRES_DAYS = 365
#: 默认额度与内嵌登记令牌同源（R30）；`le=1_000_000` 是既有 API 取值上界，不随之收窄，
#: 存量批次仍可显式放宽。
DEFAULT_MAX_USES = BUNDLED_TOKEN_MAX_USES


def new_enroll_token() -> str:
    import secrets

    return f"{TOKEN_PURPOSE}-{secrets.token_hex(16)}"


class EnrollTokenCreateRequest(BaseModel):
    """`POST` 的请求体。`expires_days` 与 `expires_at` 二者择一，缺省 365 天。"""

    model_config = {"extra": "forbid"}

    batch: str = Field(min_length=1, max_length=64)
    max_uses: int = Field(default=DEFAULT_MAX_USES, ge=1, le=1_000_000)
    expires_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: str | None = None


class EnrollTokenService:
    def __init__(self, forward: SingleWriter, *, audit: AdminAudit) -> None:
        self._forward = forward
        self._audit = audit

    async def list_tokens(self) -> dict[str, object]:
        rows = await self._forward.fetch_all(
            "SELECT enroll_id, batch_label, enabled, max_uses, used_count, expires_at,"
            " created_at FROM edge_enroll_token ORDER BY created_at DESC, enroll_id DESC"
        )
        tokens = [
            {
                "enroll_id": str(row["enroll_id"]),
                "batch": "" if row["batch_label"] is None else str(row["batch_label"]),
                "enabled": int(row["enabled"]) == 1,
                "max_uses": None if row["max_uses"] is None else int(row["max_uses"]),
                "used_count": int(row["used_count"]),
                "expires_at": None if row["expires_at"] is None else str(row["expires_at"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]
        return {"tokens": tokens}

    async def create(
        self,
        *,
        batch: str,
        max_uses: int,
        expires_at: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        token = new_enroll_token()
        enroll_id = new_ulid()
        created_at = utc_now_rfc3339()
        sealed = fingerprint_secret(token)

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
                " max_uses, used_count, expires_at, created_at)"
                " VALUES (?, ?, ?, 1, ?, 0, ?, ?)",
                (enroll_id, sealed, batch, max_uses, expires_at, created_at),
            )

        # 业务写在 forward 库、审计在 admin 库，两库不共享事务（`04` §八.1）：
        # 先写业务，成功后再记一条 ok 审计；失败时记 error 审计后原样抛出。
        try:
            await self._forward.transaction(work)
        except Exception:
            await self._audit.record(
                action=ACTION_ENROLL_TOKEN_CREATE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="error",
                resource_id=None,
                resource_type=RESOURCE_ENROLL_TOKEN,
                detail={"reason": "enroll_token_create_failed", "batch": batch},
                error_code=str(ErrorCode.E_INTERNAL),
            )
            raise
        await self._audit.record(
            action=ACTION_ENROLL_TOKEN_CREATE,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="ok",
            resource_id=enroll_id,
            resource_type=RESOURCE_ENROLL_TOKEN,
            detail={
                "reason": "enroll_token_create",
                "target": enroll_id,
                "source_ip": ip,
                "request_id": request_id,
                "batch": batch,
                "max_uses": max_uses,
            },
        )
        return {
            "enroll_id": enroll_id,
            "batch": batch,
            "max_uses": max_uses,
            "used_count": 0,
            "expires_at": expires_at,
            "created_at": created_at,
            # 明文只在这个响应里出现一次；库里只有哈希。
            "token": token,
        }

    async def revoke(
        self,
        enroll_id: str,
        *,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        def work(conn: sqlite3.Connection) -> None:
            found = conn.execute(
                "SELECT 1 FROM edge_enroll_token WHERE enroll_id = ?", (enroll_id,)
            ).fetchone()
            if found is None:
                raise _not_found(enroll_id)
            conn.execute(
                "UPDATE edge_enroll_token SET enabled = 0 WHERE enroll_id = ?", (enroll_id,)
            )

        await self._forward.transaction(work)
        await self._audit.record(
            action=ACTION_ENROLL_TOKEN_REVOKE,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="ok",
            resource_id=enroll_id,
            resource_type=RESOURCE_ENROLL_TOKEN,
            detail={
                "reason": "enroll_token_revoke",
                "target": enroll_id,
                "source_ip": ip,
                "request_id": request_id,
            },
        )
        return {"enroll_id": enroll_id, "revoked": True}


def _not_found(enroll_id: str) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_NOT_FOUND,
        "登记令牌不存在",
        hint="enroll_id 取自 GET /api/v1/admin/edge/enroll-tokens 的列表",
        details={"enroll_id": enroll_id},
    )


def _expiry(parsed: EnrollTokenCreateRequest) -> str:
    from coglink.common.time import parse_rfc3339

    if parsed.expires_at is not None:
        try:
            return to_rfc3339(parse_rfc3339(parsed.expires_at))
        except ValueError as exc:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "expires_at 不是合法的 RFC 3339 时间",
                details={"expires_at": parsed.expires_at},
            ) from exc
    days = DEFAULT_EXPIRES_DAYS if parsed.expires_days is None else parsed.expires_days
    return to_rfc3339(utc_now() + timedelta(days=days))


def build_enroll_token_router(gate: AdminGate, service: EnrollTokenService) -> APIRouter:
    router = APIRouter()

    @router.get(ADMIN_EDGE_ENROLL_TOKENS_PATH)
    async def list_enroll_tokens(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ADMIN_ROLES, action="edge.enroll_token.list")
            payload = await service.list_tokens()
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_EDGE_ENROLL_TOKENS_PATH)
    async def create_enroll_token(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        from pydantic import ValidationError

        try:
            actor = await gate.require(request, ADMIN_ROLES, action=ACTION_ENROLL_TOKEN_CREATE)
            body = await read_json_object(request)
            parsed = EnrollTokenCreateRequest.model_validate(body)
            payload = await service.create(
                batch=parsed.batch,
                max_uses=parsed.max_uses,
                expires_at=_expiry(parsed),
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=201, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.delete(ADMIN_EDGE_ENROLL_TOKEN_DETAIL_PATH)
    async def revoke_enroll_token(enroll_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request,
                ADMIN_ROLES,
                action=ACTION_ENROLL_TOKEN_REVOKE,
                resource_id=enroll_id,
            )
            payload = await service.revoke(
                enroll_id,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
