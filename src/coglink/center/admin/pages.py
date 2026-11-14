"""P4-03 的任务列表页与详情页（`specs/R4-P4.md` 注 2/注 9、ADMIN-007/010、SEC-008）。

页面只做两件事：**渲染** 与 **调用 `/api/v1/admin/*`**。三条硬约束：

1. 不直连数据库：本模块不 import SQLite 驱动 / `common.db`，也不写 SQL。取数通过
   进程内 ASGI 请求打同一进程的 Admin API（`ADMIN-010` 的「请求日志」证据）；
2. 没有模板引擎（也不新增依赖）：全部手写 HTML，任何插值一律 `html.escape`（`SEC-008`）；
3. `timeout_unknown` 只显示「可能已执行」，没有重试按钮——也不存在重试接口（`ADMIN-007`）。

页面路由不进 `protocol.routes`（注 2：UI 资产豁免），因此路径常量只放在本模块。
"""

from __future__ import annotations

import html
from collections.abc import Mapping
from typing import cast

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp

from coglink.common.log import get_logger
from coglink.protocol.routes import ADMIN_TASK_DETAIL_PATH, ADMIN_TASKS_PATH

logger = get_logger(__name__)

__all__ = ["PAGE_TASK_DETAIL_PATH", "PAGE_TASKS_PATH", "build_pages_router"]

#: 页面路由（不登记在 `protocol.routes`；注 2）。
PAGE_HOME_PATH = "/admin"
PAGE_TASKS_PATH = "/admin/tasks"
PAGE_TASK_DETAIL_PATH = "/admin/tasks/{task_id}"

#: 转发给 Admin API 的凭据头。Host 不转发：进程内请求有自己的 base_url。
_FORWARDED_HEADERS = ("authorization", "cookie", "x-request-id")

#: 未知结果的两种状态：`timeout_unknown` 与「已下发但没开始」的 `timeout_not_started`。
_UNKNOWN_STATUSES = frozenset({"timeout_unknown", "timeout_not_started"})

_STYLE = (
    "body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;margin:2rem;color:#1f2328}"
    "table{border-collapse:collapse;width:100%;margin-top:1rem}"
    "th,td{border:1px solid #d0d7de;padding:.4rem .6rem;text-align:left;vertical-align:top}"
    "th{background:#f6f8fa}"
    ".warn{background:#fff8c5;border:1px solid #d4a72c;padding:.75rem 1rem;border-radius:6px}"
    ".muted{color:#57606a}"
    "code{background:#f6f8fa;padding:.1rem .3rem;border-radius:4px}"
)


def _as_mapping(value: object) -> Mapping[str, object]:
    """把 JSON 对象收窄成只读映射；不是对象时返回空映射，不猜形状。"""
    if isinstance(value, Mapping):
        return value
    return {}


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _e(value: object) -> str:
    """唯一的插值出口：所有动态值都从这里过 `html.escape`。"""
    return html.escape(_text(value), quote=True)


def _items(payload: Mapping[str, object], key: str) -> list[object]:
    value = payload.get(key)
    return list(value) if isinstance(value, list) else []


def _page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main><h1>{_e(title)}</h1>{body}</main></body></html>"
    )


def _field_rows(fields: tuple[tuple[str, object], ...]) -> str:
    rows = "".join(f"<tr><th>{_e(label)}</th><td>{_e(value)}</td></tr>" for label, value in fields)
    return f"<table><tbody>{rows}</tbody></table>"


def _render_tasks(payload: object) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "tasks"):
        task = _as_mapping(item)
        task_id = _text(task.get("task_id"))
        link = f'<a href="/admin/tasks/{_e(task_id)}">{_e(task_id)}</a>'
        rows.append(
            "<tr>"
            f"<td>{link}</td>"
            f"<td>{_e(task.get('action'))}</td>"
            f"<td>{_e(task.get('device_id'))}</td>"
            f"<td>{_e(task.get('status'))}</td>"
            f"<td>{_e(task.get('error_code'))}</td>"
            f"<td>{_e(task.get('created_at'))}</td>"
            f"<td>{_e(task.get('duration_ms'))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="7" class="muted">暂无任务</td></tr>')
    body = (
        '<p><a href="/admin/tasks">刷新列表</a></p>'
        "<table><thead><tr><th>task_id</th><th>action</th><th>device_id</th>"
        "<th>status</th><th>error_code</th><th>created_at</th><th>duration_ms</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _page("任务列表", body)


def _error_section(data: Mapping[str, object]) -> str:
    error = _as_mapping(data.get("error"))
    code = _text(error.get("code"))
    retryable = error.get("retryable")
    if not code and retryable is None:
        return '<p class="muted">无错误对象</p>'
    return _field_rows((("code", code), ("retryable", retryable)))


def _render_task_detail(payload: object) -> str:
    task = _as_mapping(payload)
    status = _text(task.get("status"))
    outcome = _text(task.get("outcome"))
    warning = ""
    if status in _UNKNOWN_STATUSES or outcome == "unknown":
        warning = (
            '<p class="warn">命令可能已执行：中心端没有收到最终结果，最终状态以设备回包为准。</p>'
        )

    overview = _field_rows(
        (
            ("task_id", task.get("task_id")),
            ("request_id", task.get("request_id")),
            ("client_id", task.get("client_id")),
            ("device_id", task.get("device_id")),
            ("action", task.get("action")),
            ("status", task.get("status")),
            ("outcome", task.get("outcome")),
            ("error_code", task.get("error_code")),
            ("exit_code", task.get("exit_code")),
            ("duration_ms", task.get("duration_ms")),
            ("created_at", task.get("created_at")),
            ("dispatched_at", task.get("dispatched_at")),
            ("started_at", task.get("started_at")),
            ("finished_at", task.get("finished_at")),
        )
    )
    output = _as_mapping(task.get("output"))
    output_rows = _field_rows((("md5", output.get("md5")), ("size", output.get("size"))))

    events: list[str] = []
    for item in _items(task, "events"):
        event = _as_mapping(item)
        events.append(
            "<tr>"
            f"<td>{_e(event.get('event_type'))}</td>"
            f"<td>{_e(event.get('phase'))}</td>"
            f"<td>{_e(event.get('created_at'))}</td>"
            "</tr>"
        )
    if not events:
        events.append('<tr><td colspan="3" class="muted">暂无事件</td></tr>')

    body = (
        '<p><a href="/admin/tasks">返回任务列表</a></p>'
        f"{warning}"
        "<h2>概览</h2>"
        f"{overview}"
        "<h2>错误</h2>"
        f"{_error_section(task)}"
        "<h2>输出摘要</h2>"
        f"{output_rows}"
        "<h2>时间线</h2>"
        "<table><thead><tr><th>event_type</th><th>phase</th><th>created_at</th>"
        f"</tr></thead><tbody>{''.join(events)}</tbody></table>"
    )
    return _page("任务详情", body)


def _error_page(status: int, payload: object) -> HTMLResponse:
    """API 拒绝时渲染一个最小错误页；只显示 `code` / `message`，不回显 `hint`。"""
    data = _as_mapping(payload)
    error = _as_mapping(data.get("error"))
    code = _text(error.get("code")) or f"HTTP {status}"
    message = _text(error.get("message"))
    body = (
        '<p><a href="/admin/tasks">返回任务列表</a></p>'
        f"<p><code>{_e(code)}</code></p>"
        f'<p class="muted">{_e(message)}</p>'
    )
    return HTMLResponse(_page("请求失败", body), status_code=status)


def _forward_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in _FORWARDED_HEADERS:
        value = request.headers.get(name)
        if value is not None:
            headers[name] = value
    return headers


class AdminPageClient:
    """进程内 Admin API 客户端：页面取数的唯一入口。"""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def get(
        self,
        path: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
    ) -> tuple[int, object]:
        transport = httpx.ASGITransport(app=self._app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://center.internal"
        ) as client:
            response = await client.get(path, headers=dict(headers), params=params)
        # ADMIN-010 的请求日志证据：页面拿到的每一份数据都对应一条 `/api/v1/admin/*`。
        logger.info("管理页面取数", path=path, status=response.status_code)
        try:
            payload: object = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload


def build_pages_router() -> APIRouter:
    """挂页面路由；数据只从同进程的 Admin API 取。"""
    router = APIRouter()

    @router.get(PAGE_HOME_PATH)
    async def home() -> RedirectResponse:
        return RedirectResponse(PAGE_TASKS_PATH, status_code=302)

    @router.get(PAGE_TASKS_PATH, response_class=HTMLResponse)
    async def tasks_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, payload = await client.get(
            ADMIN_TASKS_PATH,
            headers=_forward_headers(request),
            params={"limit": "100"},
        )
        if status != 200:
            return _error_page(status, payload)
        return HTMLResponse(_render_tasks(payload))

    @router.get(PAGE_TASK_DETAIL_PATH, response_class=HTMLResponse)
    async def task_detail(task_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, payload = await client.get(
            ADMIN_TASK_DETAIL_PATH.format(task_id=task_id),
            headers=_forward_headers(request),
        )
        if status != 200:
            return _error_page(status, payload)
        return HTMLResponse(_render_task_detail(payload))

    return router
