"""管理员任务查询与取消路由（P2-08 扩到 P4-02；`04` §7.2、`specs/R4-P4.md`）。

P2-08 只交两条只读查询；P4-02 补齐本批的写端点 `POST .../tasks/{task_id}/cancel`
与六维过滤（task/device/action/status/code/time）。分页仍是 keyset，`limit` 边界
规则不变（ADMIN-014）。

鉴权走 `AdminGate`：读面三种角色都能看，取消是 operator + admin；viewer 的 403
由 gate 在抛出前写审计（注 10）。
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from coglink.center.admin.api import SCOPE_TASK_CANCEL, AdminApiService
from coglink.center.admin.audit import ACTION_TASK_CANCEL, IdempotencyStore
from coglink.center.admin.auth import ALL_ADMIN_ROLES, OPERATOR_ROLES
from coglink.center.admin.gate import AdminGate, client_ip
from coglink.center.admin.idempotent import remember_response, replay_response
from coglink.center.admin.tasks import TaskAudit
from coglink.center.http import error_response, json_response, read_json_object, request_id_of
from coglink.common.errors import CogLinkError
from coglink.protocol.routes import (
    ADMIN_TASK_CANCEL_PATH,
    ADMIN_TASK_DETAIL_PATH,
    ADMIN_TASKS_PATH,
)


def build_tasks_router(
    gate: AdminGate,
    audit: TaskAudit,
    service: AdminApiService,
    store: IdempotencyStore,
) -> APIRouter:
    """挂任务列表、详情与取消三条。路径取自 `protocol.routes`，不另写字面量。"""
    router = APIRouter()

    @router.get(ADMIN_TASKS_PATH)
    async def list_tasks(
        request: Request,
        limit: int | None = None,
        cursor: str | None = None,
        task_id: str | None = None,
        device_id: str | None = None,
        action: str | None = None,
        status: str | None = None,
        code: str | None = None,
        since: str | None = None,
        until: str | None = None,
        from_: str | None = Query(default=None, alias="from", description="since 的别名"),
        to: str | None = Query(default=None, description="until 的别名"),
        error_code: str | None = Query(default=None, description="code 的别名"),
        task: str | None = Query(default=None, description="task_id 的别名"),
        device: str | None = Query(default=None, description="device_id 的别名"),
    ) -> JSONResponse:
        """任务列表。`limit` 默认 50、最大 200；`cursor` 为不透明字符串。"""
        request_id = request_id_of(request)
        try:
            await gate.require(request, ALL_ADMIN_ROLES, action="admin.tasks.list")
            payload = await audit.list_tasks(
                limit=limit,
                cursor=cursor,
                task_id=task_id if task_id is not None else task,
                device_id=device_id if device_id is not None else device,
                action=action,
                status=status,
                code=code if code is not None else error_code,
                since=since if since is not None else from_,
                until=until if until is not None else to,
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_TASK_DETAIL_PATH)
    async def get_task(task_id: str, request: Request) -> JSONResponse:
        """单任务详情：`task` 行 + 事件时间线 + 脱敏后的错误与输出摘要。"""
        request_id = request_id_of(request)
        try:
            await gate.require(
                request, ALL_ADMIN_ROLES, action="admin.task.view", resource_id=task_id
            )
            payload = await audit.get_task(task_id)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.post(ADMIN_TASK_CANCEL_PATH)
    async def cancel_task(task_id: str, request: Request) -> JSONResponse:
        """取消在飞任务：转 `cancelled`；迟到结果只记 `late_result`，不覆盖终态。"""
        request_id = request_id_of(request)
        try:
            actor = await gate.require(
                request,
                OPERATOR_ROLES,
                action=ACTION_TASK_CANCEL,
                resource_id=task_id,
            )
            body = await _optional_json(request)
            replay = await replay_response(
                request,
                store,
                scope=SCOPE_TASK_CANCEL,
                body=body,
                request_id=request_id,
            )
            if replay is not None:
                return replay
            reason = body.get("reason")
            payload = await service.cancel_task(
                task_id,
                reason=reason if isinstance(reason, str) else None,
                actor=actor,
                request_id=request_id,
                ip=client_ip(request),
            )
            await remember_response(
                request,
                store,
                scope=SCOPE_TASK_CANCEL,
                body=body,
                status_code=200,
                payload=payload,
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router


async def _optional_json(request: Request) -> dict[str, object]:
    raw = await request.body()
    if not raw:
        return {}
    return await read_json_object(request)
