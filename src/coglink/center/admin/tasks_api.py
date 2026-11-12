"""管理员任务查询路由（P2-08；`05` §六、§七、`04` §7.3）。

**两条只读端点，一条写端点都没有。** `POST /api/v1/admin/tasks/{id}/cancel` 属 P4-02
（`specs/R2-P2.md` §3 越界清单），这里不挂——「路由常量表里有」不等于「本轮注册」。

鉴权沿用 `AdminAuthenticator.require_admin()`（`specs/R2-P2.md` §1：同一 Bearer 校验，
不引登录/会话/CSRF）。查询参数走 FastAPI 的类型声明：`limit` 声明成 `int`，
非整数会被框架拒成 422；但 `limit=0` / `>200` 这类**语义**非法必须由我们判
（`normalize_limit`），返回 `E_INVALID_PARAMS` 而不是 422——`ERR-005` 要求调用方
按 body 里的 `code` 走，框架级的 422 没有统一错误对象。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from coglink.center.admin.auth import AdminAuthenticator
from coglink.center.admin.tasks import TaskAudit
from coglink.center.http import error_response, json_response, request_id_of
from coglink.common.errors import CogLinkError
from coglink.protocol.routes import ADMIN_TASK_DETAIL_PATH, ADMIN_TASKS_PATH


def build_tasks_router(authenticator: AdminAuthenticator, audit: TaskAudit) -> APIRouter:
    """挂两条只读端点。路径取自 `protocol.routes` 的常量，不另写字面量。"""
    router = APIRouter()

    @router.get(ADMIN_TASKS_PATH)
    async def list_tasks(
        request: Request,
        limit: int | None = None,
        cursor: str | None = None,
        status: str | None = None,
        device_id: str | None = None,
    ) -> JSONResponse:
        """任务列表。`limit` 默认 50、最大 200；`cursor` 为不透明字符串。

        分页是 keyset（`created_at DESC, task_id DESC`），不是 `OFFSET`：
        翻页期间有新任务写入时不会漏页或重页。
        """
        request_id = request_id_of(request)
        try:
            await authenticator.require_admin(request.headers.get("authorization"))
            payload = await audit.list_tasks(
                limit=limit, cursor=cursor, status=status, device_id=device_id
            )
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    @router.get(ADMIN_TASK_DETAIL_PATH)
    async def get_task(task_id: str, request: Request) -> JSONResponse:
        """单任务详情：`task` 行 + `task_event` 时间线 + 已脱敏参数。"""
        request_id = request_id_of(request)
        try:
            await authenticator.require_admin(request.headers.get("authorization"))
            payload = await audit.get_task(task_id)
            return json_response(payload, status_code=200, request_id=request_id)
        except CogLinkError as exc:
            return error_response(exc, request_id=request_id)

    return router
