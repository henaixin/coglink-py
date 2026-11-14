"""P4-06：操作审计查询（`04` §7.4/§7.3、`specs/R4-P4.md` ADMIN-013、注 10）。

三件事：

1. **查询**：按时间倒序分页返回 `admin_audit`，字段覆盖操作者、`request_id`、
   目标、结果、`source_ip`、时间与 `detail_json` 里的 `reason`；
2. **角色**：admin 看完整敏感审计；operator/viewer 只读脱敏版（`04:276`）。
   「脱敏版」把来源 IP 抹掉，并对 `detail_json` 额外做按名脱敏；
3. **按值脱敏**：无论角色，`detail_json` 里的 `Bearer …`、`token=`、`password=`
   一律抹掉——这是注 10 的硬要求，不因为 admin 而放宽。

审计查询自身也落审计（注 10 的必写场景之一），动作名 `admin.audit.query`。
查询本身只读；`admin_audit` 的写入仍走 `AdminAudit`，不在这里拼第二条 SQL。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from coglink.center.admin.audit import (
    ACTION_AUDIT_QUERY,
    RESOURCE_ADMIN_AUDIT,
    AdminAudit,
)
from coglink.center.admin.auth import ALL_ADMIN_ROLES, AdminPrincipal
from coglink.center.admin.gate import AdminGate, client_ip
from coglink.center.admin.tasks import (
    CursorError,
    decode_cursor,
    encode_cursor,
    normalize_limit,
)
from coglink.center.http import error_response, json_response, request_id_of
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.redact import MASK, redact_text, redact_values, sanitize
from coglink.common.time import parse_rfc3339
from coglink.protocol.admin import AdminRole
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import ADMIN_AUDIT_PATH

__all__ = ["AuditQueryService", "build_audit_router"]

_RESULT_VALUES = frozenset({"ok", "error"})


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _detail_object(raw: str, *, sensitive: bool) -> dict[str, object]:
    """解析 `detail_json`；解析失败返回空对象。

    `sensitive=True`（admin）保留键名、只按值脱敏；非 admin 再叠加按名脱敏。
    两条路径都保证内联凭据不会出现在响应里。
    """
    try:
        parsed: object = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    source = {str(key): value for key, value in parsed.items()}
    if sensitive:
        redacted = redact_values(source)
        return redacted if isinstance(redacted, dict) else {}
    cleaned = sanitize(source)
    # 非 admin 的脱敏版连来源 IP 一起抹掉（detail 里常有一份 `source_ip`）。
    for key in ("source_ip", "ip"):
        if key in cleaned:
            cleaned[key] = MASK
    return cleaned


def _reason_of(detail: dict[str, object]) -> str | None:
    value = detail.get("reason")
    return None if value is None else redact_text(str(value))


def _validate_time(value: str | None, *, field: str) -> str | None:
    if value is None:
        return None
    try:
        parse_rfc3339(value)
    except ValueError as exc:
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            f"{field} 不是合法的 RFC 3339 时间",
            details={"field": field},
        ) from exc
    return value


class AuditQueryService:
    def __init__(self, writer: SingleWriter, audit: AdminAudit) -> None:
        self._writer = writer
        self._audit = audit

    async def query(
        self,
        *,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
        limit: int | None = None,
        cursor: str | None = None,
        action: str | None = None,
        result: str | None = None,
        actor_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> dict[str, object]:
        size = normalize_limit(limit)
        if result is not None and result not in _RESULT_VALUES:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "result 只能是 ok 或 error",
                details={"field": "result", "value": result},
            )
        since_value = _validate_time(since, field="since")
        until_value = _validate_time(until, field="until")

        clauses: list[str] = []
        params: list[object] = []
        if action is not None:
            if not action:
                raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "action 不能为空")
            clauses.append("action = ?")
            params.append(action)
        if result is not None:
            clauses.append("result = ?")
            params.append(result)
        if actor_id is not None:
            if not actor_id:
                raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "actor_id 不能为空")
            clauses.append("actor_id = ?")
            params.append(actor_id)
        if since_value is not None:
            clauses.append("created_at >= ?")
            params.append(since_value)
        if until_value is not None:
            clauses.append("created_at <= ?")
            params.append(until_value)
        if cursor is not None:
            try:
                anchor_time, anchor_id = decode_cursor(cursor)
            except CursorError as exc:
                raise CogLinkError(ErrorCode.E_INVALID_PARAMS, str(exc)) from exc
            clauses.append("(created_at < ? OR (created_at = ? AND audit_id < ?))")
            params.extend([anchor_time, anchor_time, anchor_id])

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._writer.fetch_all(
            "SELECT audit_id, actor_type, actor_id, action, resource_type, resource_id,"
            " request_id, ip, result, error_code, detail_json, created_at"
            f" FROM admin_audit{where}"
            " ORDER BY created_at DESC, audit_id DESC LIMIT ?",
            (*params, size + 1),
        )
        has_more = len(rows) > size
        page = rows[:size]
        sensitive = actor.role is AdminRole.ADMIN

        audits: list[dict[str, object]] = []
        for row in page:
            detail = _detail_object(str(row["detail_json"]), sensitive=sensitive)
            resource_id = _text(row["resource_id"])
            audits.append(
                {
                    "audit_id": str(row["audit_id"]),
                    "actor_type": str(row["actor_type"]),
                    "actor_id": str(row["actor_id"]),
                    "action": str(row["action"]),
                    "resource_type": str(row["resource_type"]),
                    "resource_id": resource_id,
                    "target": resource_id,
                    "request_id": str(row["request_id"]),
                    "source_ip": _text(row["ip"]) if sensitive else MASK,
                    "result": str(row["result"]),
                    "error_code": _text(row["error_code"]),
                    "reason": _reason_of(detail),
                    "detail": detail,
                    "created_at": str(row["created_at"]),
                }
            )

        next_cursor: str | None = None
        if has_more and page:
            last = page[-1]
            next_cursor = encode_cursor(str(last["created_at"]), str(last["audit_id"]))

        # 审计查询自身也落审计：先取结果、后写留痕，避免把本次查询写进它自己的结果里。
        await self._audit.record(
            action=ACTION_AUDIT_QUERY,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="ok",
            resource_id=None,
            resource_type=RESOURCE_ADMIN_AUDIT,
            detail={
                "reason": "audit_query",
                "filters": {
                    "action": action,
                    "result": result,
                    "actor_id": actor_id,
                    "since": since_value,
                    "until": until_value,
                    "limit": size,
                },
            },
        )

        return {
            "audits": audits,
            "next_cursor": next_cursor,
            "limit": size,
            "sensitive": sensitive,
        }


def build_audit_router(gate: AdminGate, service: AuditQueryService) -> APIRouter:
    router = APIRouter()

    @router.get(ADMIN_AUDIT_PATH)
    async def query_audit(
        request: Request,
        limit: int | None = None,
        cursor: str | None = None,
        action: str | None = None,
        result: str | None = None,
        actor_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(request, ALL_ADMIN_ROLES, action=ACTION_AUDIT_QUERY)
            payload = await service.query(
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
                limit=limit,
                cursor=cursor,
                action=action,
                result=result,
                actor_id=actor_id,
                since=since,
                until=until,
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
