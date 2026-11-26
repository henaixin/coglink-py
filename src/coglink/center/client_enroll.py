"""R21 一次性客户端登记：`POST /api/v1/client/enroll`。

管理员先签发短期登记码，控制端兑换一次后获得独立的 `node_id` + `client_token`。
登记码只存 argon2id 哈希；兑换时按行校验，不能按哈希检索（带盐哈希不可检索）。

跨库写入顺序与 `AdminKbService.create_node` 相同：先 forward.principal，后
knowledge.kb_node。知识库写入失败时，删除本请求刚建的 principal，并且只在
`used_node_id` 仍是本请求的 node_id 时清空 used 标记，避免误释放别人的兑换结果。
"""

from __future__ import annotations

import sqlite3
from contextlib import suppress

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from coglink.center.http import (
    error_response,
    json_response,
    params_error,
    read_json_object,
    request_id_of,
)
from coglink.common.credentials import generate_secret, hash_secret, verify_secret
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.time import parse_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.enroll import ClientEnrollRequest, ClientEnrollResponse
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import CLIENT_ENROLL_PATH

__all__ = ["ClientEnrollmentService", "build_client_enroll_router"]

TOKEN_ERROR_MESSAGE = "登记码无效、已使用或已过期"
TOKEN_ERROR_HINT = "向管理员申请新的客户端登记码；一个登记码只能兑换一次"


class _AlreadyConsumed(Exception):
    """并发兑换中败者的原子 UPDATE 未命中。"""


def _token_error() -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_AUTH_UNAUTHORIZED,
        TOKEN_ERROR_MESSAGE,
        hint=TOKEN_ERROR_HINT,
    )


def _internal_error() -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_INTERNAL,
        "客户端登记失败",
        hint="稍后重试；若持续失败，请 center 管理员检查 forward/knowledge 数据库",
    )


class ClientEnrollmentService:
    """登记码兑换服务；两个库各自通过自己的单写者落库。"""

    def __init__(self, *, forward: SingleWriter, knowledge: SingleWriter) -> None:
        self._forward = forward
        self._knowledge = knowledge

    async def exchange(self, request: ClientEnrollRequest) -> ClientEnrollResponse:
        row = await self._find_enrollment(request.code)
        if row is None:
            raise _token_error()
        if row["used_at"] is not None:
            raise _token_error()
        if parse_rfc3339(str(row["expires_at"])) <= utc_now():
            raise _token_error()

        enroll_id = str(row["enroll_id"])
        name = str(row["name"])
        node_id = new_ulid()
        client_token = generate_secret()
        sealed = hash_secret(client_token)
        created_at = utc_now_rfc3339()

        def claim_and_create_principal(conn: sqlite3.Connection) -> None:
            updated = conn.execute(
                "UPDATE client_enroll_token SET used_at = ?, used_node_id = ?"
                " WHERE enroll_id = ? AND used_at IS NULL AND expires_at > ?",
                (created_at, node_id, enroll_id, created_at),
            ).rowcount
            if updated != 1:
                raise _AlreadyConsumed
            conn.execute(
                "INSERT INTO principal"
                " (principal_id, role, entity_id, name, secret_hash, client_version, created_at)"
                " VALUES (?, 'client', ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    node_id,
                    name,
                    sealed,
                    request.client_version,
                    created_at,
                ),
            )

        try:
            await self._forward.transaction(claim_and_create_principal)
        except _AlreadyConsumed:
            raise _token_error() from None
        except Exception as exc:
            raise _internal_error() from exc

        def create_node(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO kb_node (node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
                (node_id, name, created_at),
            )

        try:
            await self._knowledge.transaction(create_node)
        except Exception as exc:
            with suppress(Exception):
                await self._compensate(
                    enroll_id=enroll_id,
                    node_id=node_id,
                    used_at=created_at,
                )
            raise _internal_error() from exc

        return ClientEnrollResponse(
            node_id=node_id,
            client_token=client_token.reveal(),
            name=name,
        )

    async def _find_enrollment(self, code: str) -> sqlite3.Row | None:
        rows = await self._forward.fetch_all(
            "SELECT enroll_id, name, token_hash, created_at, expires_at, used_at, used_node_id"
            " FROM client_enroll_token ORDER BY created_at DESC"
        )
        for row in rows:
            if verify_secret(str(row["token_hash"]), code):
                return row
        return None

    async def _compensate(self, *, enroll_id: str, node_id: str, used_at: str) -> None:
        def rollback(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM principal WHERE role = 'client' AND entity_id = ?",
                (node_id,),
            )
            conn.execute(
                "UPDATE client_enroll_token SET used_at = NULL, used_node_id = NULL"
                " WHERE enroll_id = ? AND used_at = ? AND used_node_id = ?",
                (enroll_id, used_at, node_id),
            )

        await self._forward.transaction(rollback)


def build_client_enroll_router(service: ClientEnrollmentService) -> APIRouter:
    router = APIRouter()

    @router.post(CLIENT_ENROLL_PATH)
    async def client_enroll(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            body = await read_json_object(request)
            try:
                parsed = ClientEnrollRequest.model_validate(body)
            except ValidationError as exc:
                raise params_error(exc) from exc
            payload = await service.exchange(parsed)
            return json_response(payload.to_wire(), status_code=201, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)
        except Exception:
            return error_response(_internal_error(), request_id=request_id)

    return router
