"""设备身份作废、清理与恢复的三个 Admin 端点（`04` §7.3/§7.5，`05` §3.1.2，`11` §6.5/§6.6）。

三个端点共用一条链，顺序固定：

1. `AdminAuthenticator.require_admin` —— 只有 `admin` 能写（`operator` 只读 → 403）；
2. 请求体校验 —— `reason` 必填、`older_than_days >= 1`，非法即 `E_INVALID_PARAMS`；
3. `Idempotency-Key` 命中缓存则直接返回首次结果，不重复处理；
4. 业务写入（forward 库，单写者事务）；
5. 审计（admin 库）与幂等落库。

**两张库不共享事务**（`04` §八.1：admin 不直接读对方的表）：身份状态在 forward 面，
操作留痕在 admin 面。失败路径也写审计（`result=error` + `error_code`），
否则「操作失败了但没人知道」正是这类端点最容易被忽略的盲点。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from coglink.center.admin.audit import (
    ACTION_PURGE,
    ACTION_RESET,
    ACTION_RESTORE,
    AdminAudit,
    IdempotencyStore,
)
from coglink.center.admin.auth import ADMIN_ROLES, AdminPrincipal
from coglink.center.admin.gate import AdminGate, client_ip
from coglink.center.admin.idempotent import remember_response, replay_response
from coglink.center.forward.registry import IDENTITY_RESET_REASON, ConnectionRegistry
from coglink.center.http import (
    error_response,
    json_response,
    params_error,
    read_json_object,
    request_id_of,
)
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.admin import (
    DeviceResetRequest,
    DeviceResetResponse,
    DeviceRestoreResponse,
    DeviceState,
    PurgeAffected,
    PurgeRequest,
    PurgeResponse,
)
from coglink.protocol.errors import ErrorCode
from coglink.protocol.routes import (
    ADMIN_DEVICE_PURGE_PATH,
    ADMIN_DEVICE_RESET_PATH,
    ADMIN_DEVICE_RESTORE_PATH,
)

__all__ = ["DeviceAdminService", "build_identity_router"]

#: 幂等的 scope：同一把键在 reset / restore / purge 之间不互通（否则 reset 的缓存会喂给 purge）。
SCOPE_RESET = "admin.edge.device.reset"
SCOPE_RESTORE = "admin.edge.device.restore"
SCOPE_PURGE = "admin.edge.device.purge"

#: `11` §6.6：`state` 是**推导值**，四行 SQL 就是它的唯一定义，不得新增列来表达。
STATE_FILTERS: Mapping[DeviceState, str] = {
    DeviceState.ACTIVE: "purged_at IS NULL AND reenroll_required_at IS NULL AND enabled = 1",
    DeviceState.RESET_REQUIRED: "purged_at IS NULL AND reenroll_required_at IS NOT NULL",
    DeviceState.DISABLED: "purged_at IS NULL AND reenroll_required_at IS NULL AND enabled = 0",
    DeviceState.PURGED: "purged_at IS NOT NULL",
}

_SECONDS_PER_DAY = 86400


def _not_found(device_id: str) -> CogLinkError:
    return CogLinkError(
        ErrorCode.E_DEVICE_NOT_FOUND,
        "设备不存在",
        hint="确认 device_id 取自 enroll 响应或 /api/v1/admin/edge/devices 的清单",
        details={"device_id": device_id},
    )


def _superseded(device_id: str, superseded_by: str) -> CogLinkError:
    """对已被换码取代的旧记录调 `restore`：状态冲突，不是「恢复成功」。

    `03` §五 里没有专门给这种情形的码，取语义最近的 `E_CONFLICT`（通用状态冲突，
    `retryable=false`），不新增错误码（`09` §3.1 冻结码表）。
    """
    return CogLinkError(
        ErrorCode.E_CONFLICT,
        "该身份已被换码取代，不能 restore",
        hint=(
            f"旧身份永久失效（后继 {superseded_by}）：请对现行设备操作，"
            "或让设备带 install_id 重新登记"
        ),
        details={"device_id": device_id, "superseded_by": superseded_by},
    )


def _days_since(activity_at: str, now_rfc3339: str) -> int:
    delta = parse_rfc3339(now_rfc3339) - parse_rfc3339(activity_at)
    return max(0, int(delta.total_seconds() // _SECONDS_PER_DAY))


@dataclass(frozen=True, slots=True)
class _PurgeOutcome:
    """`_apply_purge` 的回传结果：实际清理条数 + 被在线判定过滤掉的条数与实体。"""

    purged: int
    skipped_online: int
    skipped_entity_ids: frozenset[str]


class DeviceAdminService:
    """三个写端点的业务实现。所有落库都经 `SingleWriter`（与 WS 面共用同一条写队列）。"""

    def __init__(
        self,
        *,
        forward: SingleWriter,
        audit: AdminAudit,
        registry: ConnectionRegistry,
        purge_batch_limit: int = 200,
    ) -> None:
        self._forward = forward
        self._audit = audit
        self._registry = registry
        self._purge_batch_limit = purge_batch_limit

    # ------------------------------------------------------------------ reset

    async def reset(
        self, device_id: str, *, reason: str, actor: AdminPrincipal, request_id: str, ip: str | None
    ) -> dict[str, object]:
        """`05` §3.1.2(1)：`reenroll_required_at=now` + `enabled=0`，然后断开现有 WS。"""
        stamped = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> str:
            row = self._load_device(conn, device_id)
            conn.execute(
                "UPDATE principal SET reenroll_required_at = ?, enabled = 0 WHERE principal_id = ?",
                (stamped, str(row["principal_id"])),
            )
            return str(row["device_code"])

        disconnected = False

        async def audit(device_code: str) -> None:
            nonlocal disconnected
            disconnected = await self._registry.disconnect(device_id, reason=IDENTITY_RESET_REASON)
            await self._audit.record(
                action=ACTION_RESET,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=device_id,
                detail={
                    "device_code": device_code,
                    "reason": reason,
                    "ws_disconnected": disconnected,
                },
            )

        try:
            device_code = await self._forward.transaction(work, before_commit=audit)
        except CogLinkError as exc:
            await self._audit_error(ACTION_RESET, actor, request_id, ip, device_id, reason, exc)
            raise
        return DeviceResetResponse(
            device_id=device_id,
            device_code=device_code,
            reenroll_required_at=stamped,
            ws_disconnected=disconnected,
        ).to_wire()

    # ---------------------------------------------------------------- restore

    async def restore(
        self,
        device_id: str,
        *,
        reason: str | None,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        """`05` §3.1.2(3)：清四个状态字段、**保留原 `device_secret`**、不复核配额。

        但**不撤回换码**：`superseded_by` 非空的记录是「已被新身份取代」的旧记录，
        `05` §3.1.2(1) 第 6 步要求它永久 `enabled=0`。放它回去等于让旧 `device_secret`
        复活，同时让同一台机器在活跃集里出现两条记录（S22 要挡的正是这种状态回退）。
        """

        def work(conn: sqlite3.Connection) -> str:
            row = self._load_device(conn, device_id)
            if row["superseded_by"] is not None:
                raise _superseded(device_id, str(row["superseded_by"]))
            conn.execute(
                "UPDATE principal SET enabled = 1, purged_at = NULL, purge_reason = NULL,"
                " reenroll_required_at = NULL WHERE principal_id = ?",
                (str(row["principal_id"]),),
            )
            return str(row["device_code"])

        async def audit(device_code: str) -> None:
            await self._audit.record(
                action=ACTION_RESTORE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=device_id,
                detail={"device_code": device_code, "reason": reason},
            )

        try:
            device_code = await self._forward.transaction(work, before_commit=audit)
        except CogLinkError as exc:
            await self._audit_error(ACTION_RESTORE, actor, request_id, ip, device_id, reason, exc)
            raise

        return DeviceRestoreResponse(
            device_id=device_id, device_code=device_code, state=DeviceState.ACTIVE
        ).to_wire()

    # ------------------------------------------------------------------ purge

    async def purge(
        self,
        body: PurgeRequest,
        *,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
    ) -> dict[str, object]:
        """`11` §6.6：先 `dry_run` 看清单再执行；在线设备跳过；单批上限 `purge_batch_limit`。"""
        now = utc_now()
        now_text = to_rfc3339(now)
        cutoff = to_rfc3339(now - timedelta(days=body.older_than_days))
        online = sorted(self._registry.online())

        def work(conn: sqlite3.Connection) -> tuple[int, int, list[sqlite3.Row]]:
            if body.cursor is not None:
                self._check_cursor(conn, body.cursor)
            where, params = self._purge_filter(body.state, cutoff, cursor=body.cursor, online=None)
            matched = int(
                conn.execute(f"SELECT COUNT(*) FROM principal{where}", params).fetchone()[0]
            )
            skipped = 0
            if online:
                online_where, online_params = self._purge_filter(
                    body.state,
                    cutoff,
                    cursor=body.cursor,
                    online=online,
                    online_is_positive=True,
                )
                skipped = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM principal{online_where}", online_params
                    ).fetchone()[0]
                )
            page_where, page_params = self._purge_filter(
                body.state, cutoff, cursor=body.cursor, online=online or None
            )
            rows = conn.execute(
                f"SELECT principal_id, entity_id, device_code, last_seen_at, created_at,"
                f" IFNULL(last_seen_at, created_at) AS activity_at FROM principal{page_where}"
                " ORDER BY activity_at ASC, entity_id ASC LIMIT ?",
                (*page_params, self._purge_batch_limit),
            ).fetchall()
            return matched, skipped, rows

        matched, skipped, rows = await self._forward.transaction(work)

        purged: int | None = None
        # 写事务里才发现的在线设备也要计入 `skipped_online`：否则运维看到
        # 「purged=0、skipped_online=0」，会以为这一页压根没匹配到设备。
        skipped_online = skipped
        skipped_entities: frozenset[str] = frozenset()

        async def record_ok(
            *,
            purged_value: int | None,
            skipped_online_value: int,
            skipped_entity_ids: frozenset[str],
        ) -> None:
            affected_count = sum(
                1 for row in rows if str(row["entity_id"]) not in skipped_entity_ids
            )
            await self._audit.record(
                action=ACTION_PURGE,
                actor=actor,
                request_id=request_id,
                ip=ip,
                result="ok",
                resource_id=None,
                detail={
                    "reason": body.reason,
                    "older_than_days": body.older_than_days,
                    "states": [str(state) for state in body.state],
                    "dry_run": body.dry_run,
                    "matched": matched,
                    "skipped_online": skipped_online_value,
                    "affected": affected_count,
                    "purged": purged_value,
                },
            )

        if not body.dry_run and rows:

            async def audit(outcome: _PurgeOutcome) -> None:
                # 审计在写事务提交前执行：写不进去则本页的 UPDATE 整体回滚。
                await record_ok(
                    purged_value=outcome.purged,
                    skipped_online_value=skipped + outcome.skipped_online,
                    skipped_entity_ids=outcome.skipped_entity_ids,
                )

            outcome = await self._apply_purge(rows, stamped=now_text, before_commit=audit)
            purged = outcome.purged
            skipped_online += outcome.skipped_online
            skipped_entities = outcome.skipped_entity_ids
        else:
            # `dry_run` 或本页没有可清设备：没有业务写，按普通审计落库。
            await record_ok(
                purged_value=None,
                skipped_online_value=skipped_online,
                skipped_entity_ids=skipped_entities,
            )

        effective = matched - skipped_online
        truncated = effective > self._purge_batch_limit
        next_cursor = str(rows[-1]["entity_id"]) if truncated and rows else None

        affected = [
            PurgeAffected(
                device_code=str(row["device_code"]),
                last_seen_at=None if row["last_seen_at"] is None else str(row["last_seen_at"]),
                days_since_seen=_days_since(str(row["activity_at"]), now_text),
            )
            for row in rows
            if str(row["entity_id"]) not in skipped_entities
        ]

        return PurgeResponse(
            dry_run=body.dry_run,
            matched=matched,
            affected=affected,
            skipped_online=skipped_online,
            purged=purged,
            truncated=truncated,
            next_cursor=next_cursor,
        ).to_wire()

    async def _apply_purge(
        self,
        rows: Sequence[sqlite3.Row],
        *,
        stamped: str,
        before_commit: Callable[[_PurgeOutcome], Awaitable[None]] | None = None,
    ) -> _PurgeOutcome:
        """把这一页置为 `enabled=0` + `purged_at` + `purge_reason='manual'`（不删行）。

        **在线判定在写事务内重查**（`self._registry.online()`），不靠调用方在事务外取的
        那份快照：`purge` 的读事务与本写事务是两次独立事务，快照之后连上来的设备照样会被
        清掉（`11` §6.6「在线设备一律跳过」、`06` S23）。`registry.add` 走事件循环线程、
        不经过写队列，所以这里在事务里取两次在线集合（取快照时一次、临写库前一次），
        任一次判定为在线的行都不写。

        返回两类计数：实际清理的条数（`purged`）与被在线判定过滤掉的条数
        （`skipped_online`）；后者必须回传给调用方，否则运维看不到「这一页里有设备
        因为在线而没清」。
        """
        ids = [str(row["principal_id"]) for row in rows]
        entity_ids = [str(row["entity_id"]) for row in rows]

        def work(conn: sqlite3.Connection) -> _PurgeOutcome:
            # 写事务内重查在线集合（不靠调用方在事务外取的那份快照）。
            online = self._registry.online()
            # 临写库前再取一次：快照之后才连上来的设备同样不写（S23）。
            live = self._registry.online()
            skipped_ids = frozenset(
                entity_id for entity_id in entity_ids if entity_id in online or entity_id in live
            )
            target_ids = [
                principal_id
                for principal_id, entity_id in zip(ids, entity_ids, strict=True)
                if entity_id not in skipped_ids
            ]
            purged = 0
            if target_ids:
                placeholders = ", ".join("?" for _ in target_ids)
                purged = conn.execute(
                    "UPDATE principal SET enabled = 0, purged_at = ?, purge_reason = 'manual'"
                    f" WHERE principal_id IN ({placeholders})",
                    (stamped, *target_ids),
                ).rowcount
            return _PurgeOutcome(
                purged=purged,
                skipped_online=len(skipped_ids),
                skipped_entity_ids=skipped_ids,
            )

        return await self._forward.transaction(work, before_commit=before_commit)

    # ------------------------------------------------------------------ 内部

    @staticmethod
    def _load_device(conn: sqlite3.Connection, device_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT principal_id, device_code, superseded_by FROM principal"
            " WHERE role = 'edge' AND entity_id = ?",
            (device_id,),
        ).fetchone()
        if row is None:
            raise _not_found(device_id)
        return cast(sqlite3.Row, row)

    @staticmethod
    def _check_cursor(conn: sqlite3.Connection, cursor: str) -> None:
        """游标必须是库里真实存在的 `device_id`；拿一个不存在的值静默返回空页是会误导运维的。"""
        found = conn.execute(
            "SELECT 1 FROM principal WHERE role = 'edge' AND entity_id = ?", (cursor,)
        ).fetchone()
        if found is None:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "cursor 无效",
                hint="cursor 取自上一页响应的 next_cursor，不要自己拼",
                details={"field": "cursor"},
            )

    @staticmethod
    def _purge_filter(
        states: Sequence[DeviceState],
        cutoff: str,
        *,
        cursor: str | None,
        online: Sequence[str] | None,
        online_is_positive: bool = False,
    ) -> tuple[str, list[object]]:
        state_clause = " OR ".join(f"({STATE_FILTERS[state]})" for state in states)
        clauses = ["role = 'edge'", f"({state_clause})", "IFNULL(last_seen_at, created_at) < ?"]
        params: list[object] = [cutoff]
        if cursor is not None:
            clauses.append(
                "(IFNULL(last_seen_at, created_at), entity_id) >"
                " (SELECT IFNULL(last_seen_at, created_at), entity_id FROM principal"
                " WHERE entity_id = ?)"
            )
            params.append(cursor)
        if online:
            placeholders = ", ".join("?" for _ in online)
            # `skipped_online` 要的是「在线且命中筛选」，页面要的是「不在线且命中筛选」：
            # 同一个 online 列表，两个方向都得能表达，否则统计出来的永远是另一半。
            operator = "IN" if online_is_positive else "NOT IN"
            clauses.append(f"entity_id {operator} ({placeholders})")
            params.extend(online)
        return " WHERE " + " AND ".join(clauses), params

    async def _audit_error(
        self,
        action: str,
        actor: AdminPrincipal,
        request_id: str,
        ip: str | None,
        device_id: str,
        reason: str | None,
        exc: CogLinkError,
    ) -> None:
        await self._audit.record(
            action=action,
            actor=actor,
            request_id=request_id,
            ip=ip,
            result="error",
            resource_id=device_id,
            detail={"reason": reason},
            error_code=str(exc.code),
        )


async def _optional_json(request: Request) -> dict[str, object]:
    """`restore` 没有必填项（`04` 只要求「点恢复」），空体按 `{}` 处理。"""
    raw = await request.body()
    if not raw:
        return {}
    return await read_json_object(request)


def build_identity_router(
    gate: AdminGate, service: DeviceAdminService, store: IdempotencyStore
) -> APIRouter:
    """挂三个端点。路径取自 `protocol.routes` 的常量，不在这里另写一份字面量。

    角色门统一走 `AdminGate`：不是 admin 时先写 403 审计再抛错（ADMIN-016 / 注 10）。
    """
    router = APIRouter()

    @router.post(ADMIN_DEVICE_RESET_PATH)
    async def reset_device(device_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request,
                ADMIN_ROLES,
                action=ACTION_RESET,
                resource_id=device_id,
            )
            body = await read_json_object(request)
            parsed = DeviceResetRequest.model_validate(body)
            replay = await replay_response(
                request, store, scope=SCOPE_RESET, body=body, request_id=request_id
            )
            if replay is not None:
                return replay
            payload = await service.reset(
                device_id,
                reason=parsed.reason,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            await remember_response(
                request, store, scope=SCOPE_RESET, body=body, status_code=200, payload=payload
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_DEVICE_RESTORE_PATH)
    async def restore_device(device_id: str, request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request,
                ADMIN_ROLES,
                action=ACTION_RESTORE,
                resource_id=device_id,
            )
            body = await _optional_json(request)
            replay = await replay_response(
                request, store, scope=SCOPE_RESTORE, body=body, request_id=request_id
            )
            if replay is not None:
                return replay
            reason = body.get("reason")
            payload = await service.restore(
                device_id,
                reason=reason if isinstance(reason, str) else None,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            await remember_response(
                request, store, scope=SCOPE_RESTORE, body=body, status_code=200, payload=payload
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_DEVICE_PURGE_PATH)
    async def purge_devices(request: Request) -> JSONResponse:
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request,
                ADMIN_ROLES,
                action=ACTION_PURGE,
            )
            body = await read_json_object(request)
            parsed = PurgeRequest.model_validate(body)
            replay = await replay_response(
                request, store, scope=SCOPE_PURGE, body=body, request_id=request_id
            )
            if replay is not None:
                return replay
            payload = await service.purge(
                parsed, actor=actor, request_id=request_id, ip=client_ip(request)
            )
            await remember_response(
                request, store, scope=SCOPE_PURGE, body=body, status_code=200, payload=payload
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except ValidationError as exc:
            return error_response(params_error(exc), request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
