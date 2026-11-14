"""P4-02 的只读聚合与连接/取消写端点（`04` §7.2、`specs/R4-P4.md` 注 4/7/8/9/10）。

四块内容：

1. `overview`：任务 / 设备 / 连接 / 配额四组计数，字段表写死（注 8）；
2. `devices`：唯一设备清单端点（注 7），`days_since_seen` 对从未连接为 `null`，
   排序用 `IFNULL(last_seen_at, created_at)`，从未连接的设备按登记时间参与排序；
3. `connections`：进程内会话表；`close` 是注 4 新增的唯一路由；
4. `cancel`：取消在飞任务，转 `cancelled` 终态；迟到结果由状态机忽略。

所有写操作都写审计；角色判断在 `AdminGate`，403 也在这里留痕。
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Final

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from coglink.center.admin.audit import (
    ACTION_CONNECTION_CLOSE,
    ACTION_TASK_CANCEL,
    RESOURCE_ADMIN_CONNECTION,
    RESOURCE_ADMIN_TASK,
    AdminAudit,
    IdempotencyStore,
)
from coglink.center.admin.auth import (
    ALL_ADMIN_ROLES,
    OPERATOR_ROLES,
    AdminPrincipal,
)
from coglink.center.admin.gate import AdminGate, client_ip
from coglink.center.admin.idempotent import remember_response, replay_response
from coglink.center.admin.tasks import normalize_limit
from coglink.center.forward.hub import send_frame
from coglink.center.forward.registry import SESSION_READY, ConnectionRegistry
from coglink.center.forward.tasks import TERMINAL_STATUSES
from coglink.center.http import (
    error_response,
    json_response,
    read_json_object,
    request_id_of,
)
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.log import get_logger
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now_rfc3339
from coglink.protocol.admin import DeviceState
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    ADMIN_CONNECTION_CLOSE_PATH,
    ADMIN_CONNECTIONS_PATH,
    ADMIN_DEVICES_PATH,
    ADMIN_OVERVIEW_PATH,
)
from coglink.protocol.ws import ControlMessage, ControlOp

logger = get_logger(__name__)

__all__ = [
    "AdminApiService",
    "SCOPE_TASK_CANCEL",
    "SCOPE_CONNECTION_CLOSE",
    "build_admin_router",
]

#: 配额水位：达到 80% 提示（`04` §7.5 第 4 条、`specs/R4-P4.md` 注 8）。
QUOTA_WARNING_PERCENT: Final = 80

#: 排序白名单。`last_seen_at` 用 `IFNULL(last_seen_at, created_at)`：从未连接按登记时间参与排序。
SORT_EXPRESSIONS: Final[dict[str, str]] = {
    "last_seen_at": "IFNULL(last_seen_at, created_at)",
    "created_at": "created_at",
    "device_code": "IFNULL(device_code, '')",
    "name": "IFNULL(name, '')",
}

#: `state` 的四个取值来自 `11` §6.6；顺序即推导顺序（purged → reset → enabled）。
STATE_CLAUSES: Final[dict[DeviceState, str]] = {
    DeviceState.ACTIVE: "purged_at IS NULL AND reenroll_required_at IS NULL AND enabled = 1",
    DeviceState.RESET_REQUIRED: "purged_at IS NULL AND reenroll_required_at IS NOT NULL",
    DeviceState.DISABLED: "purged_at IS NULL AND reenroll_required_at IS NULL AND enabled = 0",
    DeviceState.PURGED: "purged_at IS NOT NULL",
}

SCOPE_TASK_CANCEL = "admin.tasks.cancel"
SCOPE_CONNECTION_CLOSE = "admin.connections.close"

_SECONDS_PER_DAY = 86400


def _days_since(activity_at: str, now: str) -> int:
    delta = parse_rfc3339(now) - parse_rfc3339(activity_at)
    return max(0, int(delta.total_seconds() // _SECONDS_PER_DAY))


def _device_state(row: sqlite3.Row) -> str:
    if row["purged_at"] is not None:
        return str(DeviceState.PURGED)
    if row["reenroll_required_at"] is not None:
        return str(DeviceState.RESET_REQUIRED)
    return str(DeviceState.ACTIVE if int(row["enabled"]) == 1 else DeviceState.DISABLED)


def _capabilities(raw: object) -> list[object]:
    try:
        parsed: object = json.loads(str(raw))
    except (json.JSONDecodeError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _encode_cursor(key: str, device_id: str) -> str:
    raw = json.dumps({"k": key, "i": device_id}, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, str]:
    if not cursor:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "cursor 不能为空")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload: object = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeError, json.JSONDecodeError) as exc:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "cursor 非法") from exc
    if not isinstance(payload, dict):
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "cursor 非法")
    key = payload.get("k")
    device_id = payload.get("i")
    if not isinstance(key, str) or not isinstance(device_id, str) or not device_id:
        raise CogLinkError(ErrorCode.E_INVALID_PARAMS, "cursor 非法")
    return key, device_id


@dataclass(frozen=True, slots=True)
class _CancelOutcome:
    status: str
    cancel_requested_at: str | None
    finished_at: str | None
    conn_id: str
    previous_status: str


class AdminApiService:
    def __init__(
        self,
        *,
        forward: SingleWriter,
        registry: ConnectionRegistry,
        audit: AdminAudit,
        max_devices: int,
    ) -> None:
        self._forward = forward
        self._registry = registry
        self._audit = audit
        self._max_devices = max_devices

    # ---------------------------------------------------------------- overview

    async def overview(self) -> dict[str, object]:
        """注 8：字段表固定，跨库只读，不做跨库写。"""
        task_row = await self._forward.fetch_one(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(CASE WHEN status IN ('pending','dispatched','running')"
            " THEN 1 ELSE 0 END), 0) AS running,"
            " COALESCE(SUM(CASE WHEN status IN ('failed','timeout_not_started','timeout_unknown')"
            " THEN 1 ELSE 0 END), 0) AS failed"
            " FROM task"
        )
        device_row = await self._forward.fetch_one(
            "SELECT COUNT(*) AS total FROM principal"
            " WHERE role = 'edge' AND purged_at IS NULL AND superseded_by IS NULL"
        )
        used_row = await self._forward.fetch_one(
            "SELECT COUNT(*) AS used FROM principal"
            " WHERE role = 'edge' AND enabled = 1 AND purged_at IS NULL"
        )
        edge_rows = await self._forward.fetch_all(
            "SELECT entity_id FROM principal WHERE role = 'edge' AND purged_at IS NULL"
        )

        total_tasks = int(task_row["total"]) if task_row is not None else 0
        running = int(task_row["running"]) if task_row is not None else 0
        failed = int(task_row["failed"]) if task_row is not None else 0
        total_devices = int(device_row["total"]) if device_row is not None else 0
        used = int(used_row["used"]) if used_row is not None else 0

        online_ids = self._registry.online()
        online = sum(1 for row in edge_rows if str(row["entity_id"]) in online_ids)
        offline = max(0, total_devices - online)
        active_connections = sum(
            1 for session in self._registry.all_sessions() if session.state == SESSION_READY
        )
        warning = self._max_devices > 0 and used * 100 >= self._max_devices * QUOTA_WARNING_PERCENT

        return {
            "tasks": {"total": total_tasks, "running": running, "failed": failed},
            "devices": {"total": total_devices, "online": online, "offline": offline},
            "connections": {"active": active_connections},
            "quota": {"devices_used": used, "devices_max": self._max_devices, "warning": warning},
        }

    # ----------------------------------------------------------------- devices

    async def list_devices(
        self,
        *,
        sort: str = "last_seen_at",
        order: str = "desc",
        states: Sequence[str] | None = None,
        include_purged: bool = False,
        never_connected: bool | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, object]:
        """唯一设备清单端点。`sort=last_seen_at&order=asc` 时从未连接的按 `created_at` 排序。"""
        size = normalize_limit(limit)
        expression = SORT_EXPRESSIONS.get(sort)
        if expression is None:
            raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"未知 sort：{sort}")
        direction = order.lower()
        if direction not in ("asc", "desc"):
            raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"未知 order：{order}")

        clauses = ["role = 'edge'"]
        params: list[object] = []
        if states:
            normalized: list[DeviceState] = []
            for state in states:
                try:
                    normalized.append(DeviceState(state))
                except ValueError as exc:
                    raise CogLinkError(ErrorCode.E_INVALID_PARAMS, f"未知 state：{state}") from exc
            state_clause = " OR ".join(f"({STATE_CLAUSES[item]})" for item in normalized)
            clauses.append(f"({state_clause})")
        elif not include_purged:
            clauses.append("purged_at IS NULL")
        if never_connected is True:
            clauses.append("last_seen_at IS NULL")
        elif never_connected is False:
            clauses.append("last_seen_at IS NOT NULL")

        filter_where = " WHERE " + " AND ".join(clauses)
        filter_params: list[object] = list(params)

        if cursor is not None:
            bound_key, bound_id = _decode_cursor(cursor)
            operator = ">" if direction == "asc" else "<"
            clauses.append(f"({expression}, entity_id) {operator} (?, ?)")
            params.extend([bound_key, bound_id])

        where = " WHERE " + " AND ".join(clauses)
        page_rows = await self._forward.fetch_all(
            "SELECT entity_id, device_code, install_id, name, enabled, capabilities_json,"
            " client_version, created_at, last_seen_at, reenroll_required_at, purged_at,"
            " purge_reason, evicted_by_device_id, superseded_by"
            f" FROM principal{where}"
            f" ORDER BY {expression} {direction.upper()}, entity_id {direction.upper()} LIMIT ?",
            (*params, size + 1),
        )
        count_row = await self._forward.fetch_one(
            f"SELECT COUNT(*) AS total FROM principal{filter_where}", tuple(filter_params)
        )

        has_more = len(page_rows) > size
        page = page_rows[:size]
        next_cursor: str | None = None
        if has_more and page:
            last = page[-1]
            next_cursor = _encode_cursor(str(_cursor_key(last, expression)), str(last["entity_id"]))

        now = utc_now_rfc3339()
        devices: list[dict[str, object]] = []
        for row in page:
            last_seen = None if row["last_seen_at"] is None else str(row["last_seen_at"])
            devices.append(
                {
                    "device_id": str(row["entity_id"]),
                    "device_code": None if row["device_code"] is None else str(row["device_code"]),
                    "install_id": None if row["install_id"] is None else str(row["install_id"]),
                    "name": None if row["name"] is None else str(row["name"]),
                    "state": _device_state(row),
                    "enabled": int(row["enabled"]) == 1,
                    "online": self._registry.is_online(str(row["entity_id"])),
                    "client_version": (
                        None if row["client_version"] is None else str(row["client_version"])
                    ),
                    "capabilities": _capabilities(row["capabilities_json"]),
                    "created_at": str(row["created_at"]),
                    "last_seen_at": last_seen,
                    "days_since_seen": (None if last_seen is None else _days_since(last_seen, now)),
                    "superseded_by": (
                        None if row["superseded_by"] is None else str(row["superseded_by"])
                    ),
                    "purge_reason": (
                        None if row["purge_reason"] is None else str(row["purge_reason"])
                    ),
                    "evicted_by_device_id": (
                        None
                        if row["evicted_by_device_id"] is None
                        else str(row["evicted_by_device_id"])
                    ),
                }
            )

        return {
            "devices": devices,
            "total": int(count_row["total"]) if count_row is not None else 0,
            "limit": size,
            "next_cursor": next_cursor,
        }

    # ------------------------------------------------------------- connections

    async def list_connections(self) -> dict[str, object]:
        sessions = self._registry.all_sessions()
        return {
            "connections": [
                {
                    "conn_id": session.conn_id,
                    "connection_id": session.conn_id,
                    "client_id": session.owner,
                    "device_id": session.device_id,
                    "state": session.state,
                    "created_at": to_rfc3339(session.created_at),
                }
                for session in sessions
            ],
            "total": len(sessions),
        }

    async def close_connection(
        self, conn_id: str, *, actor: AdminPrincipal, request_id: str, ip: str | None
    ) -> dict[str, object]:
        session = await self._registry.close_session(conn_id)
        if session is None:
            error = CogLinkError(
                ErrorCode.E_NOT_FOUND,
                "会话不存在",
                hint="连接可能已断开；重新 GET /api/v1/admin/connections 取当前列表",
            )
            await self._audit_error(
                action=ACTION_CONNECTION_CLOSE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                resource_id=conn_id,
                reason=None,
                error=error,
            )
            raise error
        await self._audit.record(
            action=ACTION_CONNECTION_CLOSE,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="ok",
            resource_id=conn_id,
            resource_type=RESOURCE_ADMIN_CONNECTION,
            detail={"reason": "manual_close", "device_id": session.device_id},
        )
        return {"conn_id": conn_id, "closed": True}

    # ------------------------------------------------------------------ cancel

    async def cancel_task(
        self,
        task_id: str,
        *,
        reason: str | None,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        now = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> _CancelOutcome:
            row = conn.execute(
                "SELECT status, conn_id, cancel_requested_at, finished_at"
                " FROM task WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise CogLinkError(ErrorCode.E_NOT_FOUND, "任务不存在")
            status = str(row["status"])
            conn_id = str(row["conn_id"])
            if status in TERMINAL_STATUSES:
                if status == "cancelled":
                    return _CancelOutcome(
                        status=status,
                        cancel_requested_at=(
                            None
                            if row["cancel_requested_at"] is None
                            else str(row["cancel_requested_at"])
                        ),
                        finished_at=None if row["finished_at"] is None else str(row["finished_at"]),
                        conn_id=conn_id,
                        previous_status=status,
                    )
                raise CogLinkError(
                    ErrorCode.E_CONFLICT,
                    "任务已结束，不能取消",
                    hint="终态不可回退；如需重跑请由控制端新建任务",
                )
            conn.execute(
                "UPDATE task SET status = 'cancelled', outcome = 'cancelled',"
                " cancel_requested_at = COALESCE(cancel_requested_at, ?), finished_at = ?"
                " WHERE task_id = ?",
                (now, now, task_id),
            )
            _event(conn, task_id, "cancel_requested", {"source": "admin"}, now)
            _event(conn, task_id, "cancelled", {"source": "admin"}, now)
            return _CancelOutcome(
                status="cancelled",
                cancel_requested_at=now,
                finished_at=now,
                conn_id=conn_id,
                previous_status=status,
            )

        async def audit(outcome: _CancelOutcome) -> None:
            await self._audit.record(
                action=ACTION_TASK_CANCEL,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=task_id,
                resource_type=RESOURCE_ADMIN_TASK,
                detail={
                    "reason": reason,
                    "previous_status": outcome.previous_status,
                    "status": outcome.status,
                    "conn_id": outcome.conn_id,
                },
            )

        try:
            outcome = await self._forward.transaction(work, before_commit=audit)
        except CogLinkError as exc:
            await self._audit_error(
                action=ACTION_TASK_CANCEL,
                actor=actor,
                request_id=request_id,
                ip=ip,
                resource_id=task_id,
                reason=reason,
                error=exc,
            )
            raise
        await self._notify_edge_cancel(outcome.conn_id, task_id, request_id)
        return {
            "task_id": task_id,
            "status": outcome.status,
            "cancel_requested_at": outcome.cancel_requested_at,
            "finished_at": outcome.finished_at,
        }

    async def _notify_edge_cancel(self, conn_id: str, task_id: str, request_id: str) -> None:
        session = self._registry.session_for(conn_id)
        if session is None:
            return
        try:
            await send_frame(
                session.edge_ws,
                ControlMessage(request_id=request_id, task_id=task_id, op=ControlOp.CANCEL),
            )
        except Exception:  # noqa: BLE001 - 帧已落库，连接断了不影响取消结果
            logger.exception("下发取消控制帧失败", task_id=task_id)

    async def _audit_error(
        self,
        *,
        action: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
        resource_id: str,
        reason: str | None,
        error: CogLinkError,
    ) -> None:
        """写操作失败也要留痕；否则「点了取消但什么都没发生」只能靠猜。"""
        await self._audit.record(
            action=action,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="error",
            resource_id=resource_id,
            resource_type=(
                RESOURCE_ADMIN_TASK if action == ACTION_TASK_CANCEL else RESOURCE_ADMIN_CONNECTION
            ),
            detail={"reason": reason},
            error_code=str(error.code),
        )


def _cursor_key(row: sqlite3.Row, expression: str) -> object:
    """取排序表达式对应的值。白名单里的四个表达式与四个列名一一对应。"""
    if expression.startswith("IFNULL(last_seen_at"):
        return row["last_seen_at"] if row["last_seen_at"] is not None else row["created_at"]
    if expression == "created_at":
        return row["created_at"]
    if expression.startswith("IFNULL(device_code"):
        return "" if row["device_code"] is None else row["device_code"]
    return "" if row["name"] is None else row["name"]


def _event(
    conn: sqlite3.Connection,
    task_id: str,
    event_type: str,
    data: dict[str, object],
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json, created_at)"
        " VALUES (?, ?, ?, NULL, ?, ?)",
        (new_ulid(), task_id, event_type, json.dumps(data, sort_keys=True), now),
    )


async def _optional_json(request: Request) -> dict[str, object]:
    raw = await request.body()
    if not raw:
        return {}
    return await read_json_object(request)


def build_admin_router(
    gate: AdminGate,
    service: AdminApiService,
    store: IdempotencyStore,
) -> APIRouter:
    """注册 overview / devices / connections / close 四条（`tasks` 在 `tasks_api`）。"""
    router = APIRouter()

    @router.get(ADMIN_OVERVIEW_PATH)
    async def overview(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.overview")
            payload = await service.overview()
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_DEVICES_PATH)
    async def devices(
        request: Request,
        sort: str = "last_seen_at",
        order: str = "desc",
        state: Annotated[list[str] | None, Query()] = None,
        include_purged: bool = False,
        never_connected: bool | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.devices.list")
            payload = await service.list_devices(
                sort=sort,
                order=order,
                states=state,
                include_purged=include_purged,
                never_connected=never_connected,
                limit=limit,
                cursor=cursor,
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_CONNECTIONS_PATH)
    async def connections(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.connections.list")
            payload = await service.list_connections()
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_CONNECTION_CLOSE_PATH)
    async def close_connection(connection_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request,
                OPERATOR_ROLES,
                action=ACTION_CONNECTION_CLOSE,
                resource_id=connection_id,
            )
            body = await _optional_json(request)
            replay = await replay_response(
                request,
                store,
                scope=SCOPE_CONNECTION_CLOSE,
                body=body,
                request_id=request_id,
            )
            if replay is not None:
                return replay
            payload = await service.close_connection(
                connection_id, actor=actor, request_id=request_id, ip=client_ip(request)
            )
            await remember_response(
                request,
                store,
                scope=SCOPE_CONNECTION_CLOSE,
                body=body,
                status_code=200,
                payload=payload,
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
