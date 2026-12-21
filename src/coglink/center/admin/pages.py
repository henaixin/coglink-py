"""P4-03 / P4-05 的管理页面（任务、知识库版本、审核、草稿、分发状态）。

页面只做两件事：**渲染** 与 **调用 `/api/v1/admin/*`**。四条硬约束：

1. 不直连数据库：本模块不 import SQLite 驱动 / `common.db`，也不写 SQL。取数通过
   进程内 ASGI 请求打同一进程的 Admin API（`ADMIN-010` 的「请求日志」证据）；
2. 没有模板引擎（也不新增依赖）：全部手写 HTML，任何插值一律 `html.escape`（`SEC-008`）；
3. `timeout_unknown` 只显示「可能已执行」，没有重试按钮——也不存在重试接口（`ADMIN-007`）；
4. 角色可见性由 `/api/v1/admin/me` 决定，但**隐藏按钮不等于后端放行**：真正的拒绝仍在
   API 的 `AdminGate`（注 9）。

页面路由不进 `protocol.routes`（注 2：UI 资产豁免），因此路径常量只放在本模块。
"""

from __future__ import annotations

import html
import json
import secrets
import time
from collections.abc import Mapping
from typing import Annotated, cast
from urllib.parse import parse_qs, quote, urlencode

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp

from coglink.center.admin.csrf import CSRF_FORM_FIELD
from coglink.center.admin.sessions import CSRF_COOKIE_NAME
from coglink.center.knowledge.paths import validate_relative_path
from coglink.common.errors import CogLinkError, http_status
from coglink.common.log import get_logger
from coglink.protocol.routes import (
    ADMIN_CLIENT_DETAIL_PATH,
    ADMIN_CLIENTS_PATH,
    ADMIN_DEVICE_PURGE_PATH,
    ADMIN_DEVICE_RESET_PATH,
    ADMIN_DEVICES_PATH,
    ADMIN_KB_DOCUMENT_DETAIL_PATH,
    ADMIN_KB_DOCUMENTS_PATH,
    ADMIN_KB_DRAFT_FILE_PATH,
    ADMIN_KB_DRAFT_PATH,
    ADMIN_KB_NODE_DETAIL_PATH,
    ADMIN_KB_NODES_PATH,
    ADMIN_KB_RELEASE_DETAIL_PATH,
    ADMIN_KB_RELEASE_DIFF_PATH,
    ADMIN_KB_RELEASES_PATH,
    ADMIN_KB_SEARCH_PATH,
    ADMIN_KB_SUBMISSION_APPLY_PATH,
    ADMIN_KB_SUBMISSION_DETAIL_PATH,
    ADMIN_KB_SUBMISSION_REVIEW_PATH,
    ADMIN_KB_SUBMISSIONS_PATH,
    ADMIN_ME_PATH,
    ADMIN_OVERVIEW_PATH,
    ADMIN_SESSION_PATH,
    ADMIN_TASK_DETAIL_PATH,
    ADMIN_TASKS_PATH,
)

logger = get_logger(__name__)

__all__ = [
    "PAGE_DEVICE_PURGE_PATH",
    "PAGE_CLIENT_DELETE_ACTION_PATH",
    "PAGE_CLIENT_DETAIL_PATH",
    "PAGE_CLIENT_UPDATE_ACTION_PATH",
    "PAGE_CLIENTS_PATH",
    "PAGE_DEVICE_RESET_PATH",
    "PAGE_DEVICES_PATH",
    "PAGE_DRAFT_CREATE_PATH",
    "PAGE_DRAFT_FILE_PATH",
    "PAGE_DRAFT_PATH",
    "PAGE_KB_NODES_PATH",
    "PAGE_KB_NODE_DETAIL_PATH",
    "PAGE_KB_RELEASES_PATH",
    "PAGE_KB_RELEASE_DETAIL_PATH",
    "PAGE_KB_DOCUMENTS_PATH",
    "PAGE_KB_DOCUMENT_DETAIL_PATH",
    "PAGE_KB_SEARCH_PATH",
    "PAGE_KB_PUBLISH_CONFIRM_PATH",
    "PAGE_KB_SUBMISSIONS_PATH",
    "PAGE_KB_SUBMISSION_DETAIL_PATH",
    "PAGE_TASK_DETAIL_PATH",
    "PAGE_TASKS_PATH",
    "build_pages_router",
]

#: 页面路由（不登记在 `protocol.routes`；注 2）。
PAGE_HOME_PATH = "/admin"
PAGE_LOGIN_PATH = "/admin/login"
PAGE_TASKS_PATH = "/admin/tasks"
PAGE_TASK_DETAIL_PATH = "/admin/tasks/{task_id}"

PAGE_DEVICES_PATH = "/admin/devices"

PAGE_CLIENTS_PATH = "/admin/clients"
PAGE_CLIENT_DETAIL_PATH = "/admin/clients/{node_id}"
PAGE_CLIENT_UPDATE_ACTION_PATH = "/admin/clients/{node_id}"
PAGE_CLIENT_DELETE_ACTION_PATH = "/admin/clients/{node_id}/delete"
PAGE_DEVICE_RESET_PATH = "/admin/devices/{device_id}/reset"
PAGE_DEVICE_PURGE_PATH = "/admin/devices/purge"

PAGE_KB_RELEASES_PATH = "/admin/kb/releases"
PAGE_KB_RELEASE_DETAIL_PATH = "/admin/kb/releases/{version}"
PAGE_KB_DOCUMENTS_PATH = "/admin/kb/documents"
PAGE_KB_DOCUMENT_DETAIL_PATH = "/admin/kb/documents/{path:path}"
PAGE_KB_SEARCH_PATH = "/admin/kb/search"
PAGE_KB_PUBLISH_CONFIRM_PATH = "/admin/kb/release-confirm"
PAGE_KB_SUBMISSIONS_PATH = "/admin/kb/submissions"
PAGE_KB_SUBMISSION_DETAIL_PATH = "/admin/kb/submissions/{submission_id}"
PAGE_DRAFT_PATH = "/admin/kb/draft"
PAGE_DRAFT_CREATE_PATH = "/admin/kb/draft/create"
PAGE_DRAFT_FILE_PATH = "/admin/kb/draft/files/{path:path}"
PAGE_KB_NODES_PATH = "/admin/kb/nodes"
PAGE_KB_NODE_DETAIL_PATH = "/admin/kb/nodes/{node_id}"

#: 页面上的写操作入口。它们是**页面路由**，不是 API；数据仍转交 `/api/v1/admin/*`。
PAGE_KB_REVIEW_ACTION_PATH = "/admin/kb/submissions/{submission_id}/review"
PAGE_DRAFT_FILE_SAVE_PATH = "/admin/kb/draft/files/{path:path}"
PAGE_DRAFT_FILE_DELETE_PATH = "/admin/kb/draft/delete/{path:path}"
PAGE_KB_PUBLISH_ACTION_PATH = "/admin/kb/releases"
PAGE_KB_APPLY_ACTION_PATH = "/admin/kb/submissions/{submission_id}/apply"
PAGE_KB_BATCH_ACTION_PATH = "/admin/kb/submissions/batch"

#: 转发给 Admin API 的凭据头。Host 不转发：进程内请求有自己的 base_url。
_FORWARDED_HEADERS = ("authorization", "cookie", "x-request-id", "x-csrf-token")

#: 未知结果的两种状态：`timeout_unknown` 与「已下发但没开始」的 `timeout_not_started`。
_UNKNOWN_STATUSES = frozenset({"timeout_unknown", "timeout_not_started"})

_ROLE_ADMIN = "admin"
_ROLE_OPERATOR = "operator"
_ROLE_VIEWER = "viewer"

#: 清理确认令牌：预览签发、执行消费；只在页面侧短期保存，不落库（P4-02b）。
_PURGE_CONFIRM_TTL_SECONDS = 600
_PURGE_PENDING: dict[str, tuple[float, str]] = {}
_PURGE_USED: dict[str, float] = {}
_PAGE_SIZES = (10, 20, 50, 100)

_STYLE = (
    ":root{color-scheme:light}"
    "*{box-sizing:border-box}"
    "body{margin:0;background:#f6f8fa;color:#1f2328;"
    "font-family:system-ui,-apple-system,'Segoe UI',sans-serif;font-size:15px;line-height:1.6}"
    "main{max-width:1100px;margin:0 auto;padding:1.5rem 1.25rem 3rem}"
    "h1{font-size:1.5rem;line-height:1.3;margin:.25rem 0 1rem;color:#0d1117}"
    "h2{font-size:1.125rem;margin:1.75rem 0 .75rem;padding-bottom:.35rem;"
    "color:#0d1117;border-bottom:1px solid #d0d7de}"
    "p{margin:.6rem 0}"
    "a{color:#0969da;text-decoration:none}"
    "a:hover{text-decoration:underline}"
    ".muted{color:#656d76;font-size:.875rem}"
    "nav{display:flex;flex-wrap:wrap;align-items:center;gap:.4rem 1rem;"
    "max-width:1100px;margin:0 auto;padding:1rem 1.25rem;background:#fff;"
    "border-bottom:1px solid #d0d7de}"
    "nav a{font-weight:500}"
    "nav .muted{margin-left:auto}"
    "table{border-collapse:collapse;width:100%;margin:1rem 0;background:#fff;"
    "border:1px solid #d0d7de;border-radius:6px}"
    "th,td{border-bottom:1px solid #d8dee4;padding:.5rem .7rem;text-align:left;"
    "vertical-align:top}"
    "thead th{position:sticky;top:0;z-index:1;background:#f6f8fa;color:#424a53;"
    "font-weight:600;white-space:nowrap}"
    "tbody tr:nth-child(even){background:#f6f8fa}"
    "tbody tr:hover{background:#eef2f6}"
    "tbody tr:last-child td{border-bottom:0}"
    "td.st-ok,td.st-fail,td.st-run{font-weight:600;border-radius:4px}"
    "td.st-ok{background:#dafbe1;color:#116329}"
    "td.st-fail{background:#ffebe9;color:#cf222e}"
    "td.st-run{background:#fff8c5;color:#7d4e00}"
    "input,select,button{font:inherit;height:2.25rem;padding:0 .6rem;"
    "border:1px solid #d0d7de;border-radius:6px;background:#fff;color:inherit}"
    "input:focus-visible,select:focus-visible,button:focus-visible,"
    "textarea:focus-visible{outline:2px solid #0969da;outline-offset:1px}"
    "button{cursor:pointer;font-weight:600;background:#1f883d;color:#fff;"
    "border-color:#1a7f37;padding:0 1rem}"
    "button:hover{background:#1a7f37}"
    "button:active{background:#176b30}"
    "button:disabled{cursor:not-allowed;opacity:.6}"
    "textarea{width:100%;min-height:14rem;padding:.6rem;font-family:ui-monospace,monospace;"
    "border:1px solid #d0d7de;border-radius:6px}"
    "code,pre{background:#f6f8fa;padding:.1rem .3rem;border-radius:4px;"
    "font-family:ui-monospace,monospace}"
    "pre{overflow:auto;padding:.75rem}"
    "form.inline{display:inline-block;margin-right:.5rem}"
    ".pagination{display:flex;align-items:center;gap:1rem;margin:1rem 0;flex-wrap:wrap}"
    ".pagination a{font-weight:600}"
    ".warn{background:#fff8c5;border:1px solid #d4a72c;padding:.75rem 1rem;border-radius:6px}"
    ".danger{background:#ffebe9;border:1px solid #cf222e;color:#82071e;"
    "padding:.75rem 1rem;border-radius:6px}"
    "body.login main{max-width:24rem;margin:8vh auto;padding:1.75rem;background:#fff;"
    "border:1px solid #d0d7de;border-radius:10px;box-shadow:0 1px 3px rgba(31,35,40,.08)}"
    "body.login h1{text-align:center;margin:0 0 1.25rem}"
    "body.login label{display:block;margin-top:.5rem;font-size:.875rem;color:#424a53}"
    "body.login input{width:100%;margin:.25rem 0 .9rem}"
    "body.login button{width:100%}"
    "@media (max-width:720px){"
    "main{padding:1rem .75rem 2rem}"
    "nav{padding:.75rem}"
    "nav .muted{margin-left:0;flex-basis:100%}"
    "table{display:block;overflow-x:auto;white-space:nowrap;border:0}"
    "}"
)

#: 状态列配色：整格恰好等于这些值时套上对应色块类。
_STATUS_COLORS = (
    ("success", "st-ok"),
    ("ok", "st-ok"),
    ("accepted", "st-ok"),
    ("completed", "st-ok"),
    ("applied", "st-ok"),
    ("active", "st-ok"),
    ("online", "st-ok"),
    ("failed", "st-fail"),
    ("error", "st-fail"),
    ("rejected", "st-fail"),
    ("disabled", "st-fail"),
    ("purged", "st-fail"),
    ("running", "st-run"),
    ("pending", "st-run"),
    ("dispatched", "st-run"),
    ("started", "st-run"),
    ("in_progress", "st-run"),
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


def _mark_status(body: str) -> str:
    """给状态列的裸值加色块类；只命中整格恰好是状态词的情况。"""
    rendered = body
    for value, css in _STATUS_COLORS:
        rendered = rendered.replace(f"<td>{value}</td>", f'<td class="{css}">{value}</td>')
    return rendered


def _items(payload: Mapping[str, object], key: str) -> list[object]:
    value = payload.get(key)
    return list(value) if isinstance(value, list) else []


def _total(payload: Mapping[str, object]) -> int | None:
    value = payload.get("total")
    return value if isinstance(value, int) else None


def _link(href: str, label: object) -> str:
    return f'<a href="{_e(href)}">{_e(label)}</a>'


def _csrf_token(request: Request) -> str:
    """页面渲染用的 CSRF 明文：登录时随会话一起下发的独立 cookie。"""
    return request.cookies.get(CSRF_COOKIE_NAME, "")


def _page(title: str, body: str, *, role: str | None = None, body_class: str = "") -> str:
    navigation = ""
    if role is not None:
        links = [
            ("任务", PAGE_TASKS_PATH),
            ("客户端", PAGE_CLIENTS_PATH),
            ("设备", PAGE_DEVICES_PATH),
            ("知识库版本", PAGE_KB_RELEASES_PATH),
            ("正式文件", PAGE_KB_DOCUMENTS_PATH),
            ("知识库搜索", PAGE_KB_SEARCH_PATH),
            ("提交审核", PAGE_KB_SUBMISSIONS_PATH),
        ]
        if role != _ROLE_VIEWER:
            links.append(("待发布", PAGE_DRAFT_PATH))
        navigation = (
            "<nav>"
            + "".join(_link(href, label) for label, href in links)
            + f'<span class="muted">角色：{_e(role)}</span></nav>'
        )
    body_attr = f' class="{_e(body_class)}"' if body_class else ""
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>"
        f"<body{body_attr}>{navigation}<main><h1>{_e(title)}</h1>"
        f"{_mark_status(body)}</main></body></html>"
    )


def _field_rows(fields: tuple[tuple[str, object], ...]) -> str:
    rows = "".join(f"<tr><th>{_e(label)}</th><td>{_e(value)}</td></tr>" for label, value in fields)
    return f"<table><tbody>{rows}</tbody></table>"


def _page_query(
    *,
    path: str,
    params: Mapping[str, object],
    page: int | None = None,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
) -> str:
    values: list[tuple[str, str]] = [
        (key, _text(value)) for key, value in params.items() if _text(value) != ""
    ]
    if page is not None and page > 1:
        values.append(("page", str(page)))
    if cursor:
        values.append(("cursor", cursor))
    for previous in prev_cursors or []:
        values.append(("prev_cursor", previous))
    query = urlencode(values)
    return f"{path}?{query}" if query else path


def _page_size(value: int | None) -> int:
    return value if value is not None and 1 <= value <= 200 else 50


def _requested_page_size(value: int | None) -> int:
    # Keep the historical one-row contract used by document-page callers.
    return value if value == 1 or value in _PAGE_SIZES else 50


async def _paged_get(
    client: AdminPageClient,
    path: str,
    *,
    headers: Mapping[str, str],
    params: Mapping[str, str],
    page: int,
    cursor: str | None,
) -> tuple[int, object, int, str | None, list[str], str]:
    """用 cursor 链把页面 URL 中的页码定位到后端页面。"""
    target = max(1, page)
    base = dict(params)
    if cursor:
        status, payload = await client.get(
            path, headers=headers, params={**base, "cursor": cursor}
        )
        return status, payload, target, cursor, [], ""

    current_cursor: str | None = None
    previous: list[str] = []
    for current_page in range(1, target + 1):
        request_params = dict(base)
        if current_cursor:
            request_params["cursor"] = current_cursor
        status, payload = await client.get(path, headers=headers, params=request_params)
        if status != 200:
            return status, payload, current_page, current_cursor, previous, ""
        if current_page == target:
            return status, payload, current_page, current_cursor, previous, ""
        next_cursor = _text(_as_mapping(payload).get("next_cursor")) or None
        if next_cursor is None:
            return (
                status,
                payload,
                current_page,
                current_cursor,
                previous,
                f"请求的第 {target} 页超出范围，已显示第 {current_page} 页。",
            )
        if current_cursor:
            previous.append(current_cursor)
        current_cursor = next_cursor
    raise AssertionError("unreachable")


def _render_pagination(
    payload: Mapping[str, object],
    *,
    path: str,
    params: Mapping[str, object],
    current_cursor: str | None,
    prev_cursors: list[str],
    count: int,
    total: int | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    cursor_history_mode = page == 1 and bool(current_cursor or prev_cursors)
    page_number = (
        len(prev_cursors) + (2 if current_cursor else 1)
        if cursor_history_mode
        else max(1, page)
    )
    summary = f"第 {page_number} 页 / 本页 {count} 条"
    raw_page_size = payload.get("limit")
    page_size = _page_size(raw_page_size if isinstance(raw_page_size, int) else None)
    page_total: int | None = None
    if total is not None:
        page_total = (total + page_size - 1) // page_size if total else 0
        summary += f" / 共 {total} 条，约 {page_total} 页"
    if payload.get("next_cursor"):
        summary += " / 还有下一页"
    else:
        summary += " / 最后一页"
    if total is None:
        summary += " / 总数暂不可用"

    controls: list[str] = []
    link_params = {**params, "limit": page_size}
    if page_number > 1:
        if cursor_history_mode:
            controls.append(_link(_page_query(path=path, params=link_params, page=1), "首页"))
            previous_cursor = prev_cursors[-1] if prev_cursors else None
            previous_stack = prev_cursors[:-1] if prev_cursors else []
            previous_params = (
                {key: value for key, value in params.items() if key != "limit"}
                if page_size == 1
                else link_params
            )
            controls.append(
                _link(
                    _page_query(
                        path=path,
                        params=previous_params,
                        cursor=previous_cursor,
                        prev_cursors=previous_stack,
                    ),
                    "上一页",
                )
            )
        else:
            controls.append(_link(_page_query(path=path, params=link_params, page=1), "首页"))
            controls.append(
                _link(
                    _page_query(path=path, params=link_params, page=page_number - 1), "上一页"
                )
            )
    else:
        controls.extend(
            ['<span class="disabled">首页</span>', '<span class="disabled">上一页</span>']
        )
    if page_total is not None and page_total > 0:
        visible = {1, page_total, page_number}
        visible.update(range(max(1, page_number - 2), min(page_total, page_number + 2) + 1))
        last_number = 0
        for number in sorted(visible):
            if number > last_number + 1:
                controls.append('<span class="ellipsis">…</span>')
            label = str(number)
            controls.append(
                f'<span class="current">{label}</span>'
                if number == page_number
                else _link(_page_query(path=path, params=link_params, page=number), label)
            )
            last_number = number
    next_available = bool(payload.get("next_cursor"))
    if page_total is None or page_number < page_total:
        next_cursor = _text(payload.get("next_cursor")) or None
        next_href = _page_query(
            path=path,
            params=link_params,
            page=page_number + 1,
            cursor=next_cursor,
        )
        controls.append(
            _link(next_href, "下一页")
            if next_available or page_total is not None
            else '<span class="disabled">下一页</span>'
        )
    else:
        controls.append('<span class="disabled">下一页</span>')
    if page_total is not None and page_total > 0 and page_number < page_total:
        controls.append(
            _link(_page_query(path=path, params=link_params, page=page_total), "末页")
        )
    else:
        controls.append('<span class="disabled">末页</span>')
    selector_params = {key: value for key, value in params.items() if key not in {"limit", "page"}}
    hidden = "".join(
        f'<input type="hidden" name="{_e(key)}" value="{_e(value)}">'
        for key, value in selector_params.items()
        if _text(value)
    )
    selector = (
        f'<form class="pagination-size" method="get" action="{_e(path)}">{hidden}'
        '<input type="hidden" name="page" value="1">'
        '<label>每页 <select name="limit" onchange="this.form.submit()">'
        + "".join(
            f'<option value="{size}"{" selected" if size == page_size else ""}>{size}</option>'
            for size in _PAGE_SIZES
        )
        + '</select> 条</label></form>'
    )
    jump = (
        f'<form class="pagination-jump" method="get" action="{_e(path)}">{hidden}'
        f'<input type="hidden" name="limit" value="{_e(page_size)}">'
        '<label>跳转到 <input name="page" type="number" min="1"'
        f' max="{_e(page_total)}" value="{page_number}" required></label>'
        '<button type="submit">跳转</button></form>'
    ) if page_total is not None and page_total > 0 else ""
    note = f'<p class="warn">{_e(notice)}</p>' if notice else ""
    return (
        f'<section class="pagination"><p>{_e(summary)}</p>{note}'
        f'<div class="pagination-controls">{" ".join(controls)}</div>{selector}{jump}</section>'
    )


def _render_tasks(
    payload: object,
    *,
    role: str,
    status_filter: str | None = None,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "tasks"):
        task = _as_mapping(item)
        task_id = _text(task.get("task_id"))
        link = _link(f"/admin/tasks/{quote(task_id, safe='')}", task_id)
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
        rows.append(
            '<tr><td colspan="7" class="muted">'
            "暂无任务。下一步：点击“刷新列表”，或确认设备已连接。</td></tr>"
        )
    previous = prev_cursors or []
    raw_page_size = data.get("limit")
    page_size = _page_size(raw_page_size if isinstance(raw_page_size, int) else None)
    page_params = {"status": status_filter or "", "limit": page_size}
    refresh_href = _page_query(
        path=PAGE_TASKS_PATH,
        params=page_params,
        page=page,
        cursor=cursor,
        prev_cursors=previous,
    )
    body = (
        f'<p>{_link(refresh_href, "刷新列表")}</p>'
        + _render_pagination(
            data,
            path=PAGE_TASKS_PATH,
            params=page_params,
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(data, "tasks")),
            total=_total(data),
            page=page,
            notice=notice,
        )
        + "<table><thead><tr><th>task_id</th><th>action</th><th>device_id</th>"
        "<th>status</th><th>error_code</th><th>created_at</th><th>duration_ms</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _page("任务列表", body, role=role)


def _error_section(data: Mapping[str, object]) -> str:
    error = _as_mapping(data.get("error"))
    code = _text(error.get("code"))
    retryable = error.get("retryable")
    if not code and retryable is None:
        return '<p class="muted">无错误对象</p>'
    return _field_rows((("code", code), ("retryable", retryable)))


def _render_task_detail(payload: object, *, role: str) -> str:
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
    return _page("任务详情", body, role=role)


def _error_page(
    status: int,
    payload: object,
    *,
    back_href: str = PAGE_TASKS_PATH,
    back_label: str = "返回任务列表",
) -> HTMLResponse:
    """API 拒绝时渲染一个最小错误页；只显示 `code` / `message`，不回显 `hint`。"""
    data = _as_mapping(payload)
    error = _as_mapping(data.get("error"))
    code = _text(error.get("code")) or f"HTTP {status}"
    message = _text(error.get("message")) or "请求没有成功完成。"
    body = (
        f'<p class="danger">{_e(message)}</p>'
        f"<p>错误码：<code>{_e(code)}</code></p>"
        '<p class="muted">下一步：请返回上一页重试；'
        "如果问题持续，请联系管理员并提供上面的错误码。</p>"
        f"<p>{_link(back_href, back_label)}</p>"
    )
    return HTMLResponse(_page("请求失败", body), status_code=status)


def _synthetic_error(code: str, message: str) -> dict[str, object]:
    return {"error": {"code": code, "message": message}}


def _is_stale_draft_cursor(payload: object) -> bool:
    data = _as_mapping(payload)
    error = _as_mapping(data.get("error"))
    details = _as_mapping(error.get("details"))
    return details.get("reason") == "stale_revision"


def _login_url(request: Request) -> str:
    """未登录时跳登录页，并带上原始路径（只允许站内 `/admin` 路径）。"""
    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return f"{PAGE_LOGIN_PATH}?next={quote(target, safe='')}"


def _safe_next(raw: str | None) -> str:
    """登录后的回跳只接受站内 `/admin` 路径，挡开放重定向与登录页自环。"""
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return PAGE_TASKS_PATH
    if raw == PAGE_LOGIN_PATH or raw.startswith(f"{PAGE_LOGIN_PATH}?"):
        return PAGE_TASKS_PATH
    if raw != PAGE_HOME_PATH and not raw.startswith(f"{PAGE_HOME_PATH}/"):
        return PAGE_TASKS_PATH
    return raw


def _auth_failure(
    status: int,
    payload: object,
    request: Request,
    *,
    back_href: str,
    back_label: str,
) -> Response:
    """401 按 ADMIN-001 跳登录页；其余错误仍渲染最小错误页。"""
    if status == 401:
        return RedirectResponse(_login_url(request), status_code=302)
    return _error_page(status, payload, back_href=back_href, back_label=back_label)


def _render_login(*, next_path: str, username: str = "", error: str = "") -> str:
    notice = "" if not error else f'<p class="danger">{_e(error)}</p>'
    body = (
        f"{notice}"
        f'<form method="post" action="{PAGE_LOGIN_PATH}">'
        f'<input type="hidden" name="next" value="{_e(next_path)}">'
        '<label for="login-username">用户名</label>'
        f'<input id="login-username" name="username" placeholder="用户名" '
        f'value="{_e(username)}" required>'
        '<label for="login-password">密码</label>'
        '<input id="login-password" name="password" type="password" placeholder="密码" required>'
        '<button type="submit">登录</button>'
        "</form>"
    )
    return _page("管理员登录", body, body_class="login")


def _forward_headers(request: Request, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in _FORWARDED_HEADERS:
        value = request.headers.get(name)
        if value is not None:
            headers[name] = value
    # 浏览器表单没有 `X-CSRF-Token` 头；中间件校验隐藏字段后把同一个 token
    # 放在 `request.state`，这里再转给进程内 Admin API，否则内层请求会 403。
    state_token = getattr(request.state, "csrf_token", None)
    if isinstance(state_token, str) and state_token:
        headers.setdefault("x-csrf-token", state_token)
    if extra is not None:
        for name, value in extra.items():
            headers.setdefault(name, value)
    return headers


async def _form(request: Request) -> dict[str, str]:
    """解析 `application/x-www-form-urlencoded`；不引第三方表单依赖。"""
    raw = await request.body()
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    parsed = parse_qs(decoded, keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items() if values}


async def _form_values(request: Request) -> dict[str, list[str]]:
    """解析表单并保留多值字段（批量勾选 `submission_id` 用）。"""
    raw = await request.body()
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return parse_qs(decoded, keep_blank_values=True)


def _json_payload(response: httpx.Response) -> object:
    try:
        payload: object = response.json()
    except ValueError:
        payload = None
    return payload


class AdminPageClient:
    """进程内 Admin API 客户端：页面取数与写操作转发的唯一入口。"""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, object] | None = None,
    ) -> tuple[int, object]:
        response = await self._send(
            method, path, headers=headers, params=params, json_body=json_body
        )
        # ADMIN-010 的请求日志证据：页面拿到的每一份数据都对应一条 `/api/v1/admin/*`。
        logger.info("管理页面取数", path=path, status=response.status_code)
        return response.status_code, _json_payload(response)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, object] | None = None,
    ) -> httpx.Response:
        transport = httpx.ASGITransport(app=self._app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://center.internal"
        ) as client:
            return await client.request(
                method,
                path,
                headers=dict(headers),
                params=params,
                json=None if json_body is None else dict(json_body),
            )

    async def login(self, username: str, password: str) -> tuple[int, object, list[str]]:
        """页面登录：把表单转成 API 的 JSON 请求，并取回要转写的 `Set-Cookie`。"""
        response = await self._send(
            "POST",
            ADMIN_SESSION_PATH,
            headers={},
            json_body={"username": username, "password": password},
        )
        logger.info("管理页面登录", path=ADMIN_SESSION_PATH, status=response.status_code)
        return (
            response.status_code,
            _json_payload(response),
            response.headers.get_list("set-cookie"),
        )

    async def get(
        self,
        path: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
    ) -> tuple[int, object]:
        return await self.request("GET", path, headers=headers, params=params)


async def _current_role(
    client: AdminPageClient, request: Request
) -> tuple[str | None, int, object]:
    status, payload = await client.get(ADMIN_ME_PATH, headers=_forward_headers(request))
    if status != 200:
        return None, status, payload
    return _text(_as_mapping(payload).get("role")), status, payload


def _quote_path(value: str) -> str:
    return quote(value, safe="/")


def _api_file_path(path: str) -> str:
    """`{path:path}` 含冒号，不能走 `str.format`（会被当成格式说明符）。"""
    return ADMIN_KB_DRAFT_FILE_PATH.replace("{path:path}", _quote_path(path))


def _api_document_path(path: str) -> str:
    return ADMIN_KB_DOCUMENT_DETAIL_PATH.replace("{path:path}", _quote_path(path))


def _quote_segment(value: str) -> str:
    return quote(value, safe="")


# ------------------------------------------------------------------ 知识库页面


def _render_releases(
    payload: object,
    *,
    role: str,
    csrf: str,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "releases"):
        release = _as_mapping(item)
        version = _text(release.get("version"))
        link = _link(f"{PAGE_KB_RELEASES_PATH}/{_quote_segment(version)}", version)
        rows.append(
            "<tr>"
            f"<td>{link}</td>"
            f"<td>{_e(release.get('base_version'))}</td>"
            f"<td>{_e(release.get('summary'))}</td>"
            f"<td>{_e(release.get('file_count'))}</td>"
            f"<td>{_e(release.get('size'))}</td>"
            f"<td>{_e(release.get('created_by'))}</td>"
            f"<td>{_e(release.get('created_at'))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="7" class="muted">暂无已发布版本</td></tr>')

    publish = ""
    if role == _ROLE_ADMIN:
        publish = (
            "<h2>发布草稿</h2>"
            f'<form method="get" action="{PAGE_KB_PUBLISH_CONFIRM_PATH}">'
            '<p><input name="summary" placeholder="版本说明" size="60"></p>'
            '<p><button type="submit">发布草稿</button></p>'
            "</form>"
        )
    previous = prev_cursors or []
    raw_page_size = data.get("limit")
    page_size = _page_size(raw_page_size if isinstance(raw_page_size, int) else None)
    refresh_href = _page_query(
        path=PAGE_KB_RELEASES_PATH,
        params={"limit": page_size},
        page=page,
        cursor=cursor,
        prev_cursors=previous,
    )
    body = (
        f"<p>{_link(refresh_href, '刷新列表')}</p>"
        f"{publish}"
        "<table><thead><tr><th>version</th><th>base_version</th><th>summary</th>"
        "<th>file_count</th><th>size</th><th>created_by</th><th>created_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        + _render_pagination(
            data,
            path=PAGE_KB_RELEASES_PATH,
            params={"limit": page_size},
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(data, "releases")),
            total=_total(data),
            page=page,
            notice=notice,
        )
    )
    return _page("知识库版本", body, role=role)


def _render_release_detail(
    payload: object, *, diff_payload: object, from_version: str | None, role: str
) -> str:
    release = _as_mapping(payload)
    overview = _field_rows(
        (
            ("version", release.get("version")),
            ("base_version", release.get("base_version")),
            ("summary", release.get("summary")),
            ("manifest_md5", release.get("manifest_md5")),
            ("file_count", release.get("file_count")),
            ("size", release.get("size")),
            ("created_by", release.get("created_by")),
            ("created_at", release.get("created_at")),
        )
    )

    files: list[str] = []
    for item in _items(release, "files"):
        file_item = _as_mapping(item)
        path = _text(file_item.get("path"))
        file_link = _link(
            f"{PAGE_KB_DOCUMENT_DETAIL_PATH.replace('{path:path}', _quote_path(path))}"
            f"?version={_quote_segment(_text(release.get('version')))}",
            path,
        )
        files.append(
            "<tr>"
            f"<td>{file_link}</td>"
            f"<td>{_e(file_item.get('md5'))}</td>"
            f"<td>{_e(file_item.get('size'))}</td>"
            "</tr>"
        )
    if not files:
        files.append('<tr><td colspan="3" class="muted">清单为空</td></tr>')

    changes: list[str] = []
    diff_data = _as_mapping(diff_payload)
    for item in _items(diff_data, "changes"):
        change = _as_mapping(item)
        changes.append(
            "<tr>"
            f"<td>{_e(change.get('path'))}</td>"
            f"<td>{_e(change.get('action'))}</td>"
            f"<td>{_e(change.get('md5'))}</td>"
            f"<td>{_e(change.get('size'))}</td>"
            "</tr>"
        )
    if not changes:
        empty = "无基线版本，无法比较" if from_version is None else "与该版本无差异"
        changes.append(f'<tr><td colspan="4" class="muted">{empty}</td></tr>')

    diff_label = f"与 {from_version} 的差异" if from_version is not None else "版本差异"
    body = (
        f"<p>{_link(PAGE_KB_RELEASES_PATH, '返回版本列表')}</p>"
        "<h2>发布详情</h2>"
        f"{overview}"
        "<h2>完整清单</h2>"
        "<table><thead><tr><th>path</th><th>md5</th><th>size</th>"
        f"</tr></thead><tbody>{''.join(files)}</tbody></table>"
        f"<h2>{_e(diff_label)}</h2>"
        "<table><thead><tr><th>path</th><th>action</th><th>md5</th><th>size</th>"
        f"</tr></thead><tbody>{''.join(changes)}</tbody></table>"
    )
    return _page("版本详情", body, role=role)


def _render_documents(
    payload: object,
    *,
    role: str,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    version = _text(data.get("version"))
    rows: list[str] = []
    for item in _items(data, "documents"):
        document = _as_mapping(item)
        path = _text(document.get("path"))
        href = (
            f"{PAGE_KB_DOCUMENT_DETAIL_PATH.replace('{path:path}', _quote_path(path))}"
            f"?version={_quote_segment(version)}"
        )
        rows.append(
            f"<tr><td>{_link(href, path)}</td>"
            f"<td>{_e(document.get('md5'))}</td><td>{_e(document.get('size'))}</td></tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="3" class="muted">该版本没有文件</td></tr>')
    previous = prev_cursors or []
    body = (
        f"<p>{_link(PAGE_KB_RELEASES_PATH, '返回版本列表')} · 版本 {_e(version)} · "
        f"共 {_e(data.get('total'))} 个文件</p>"
        "<table><thead><tr><th>path</th><th>md5</th><th>size</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        + _render_pagination(
            data,
            path=PAGE_KB_DOCUMENTS_PATH,
            params={"version": version},
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(data, "documents")),
            total=_total(data),
            page=page,
            notice=notice,
        )
    )
    return _page("正式文件", body, role=role)


def _render_document(payload: object, *, role: str) -> str:
    data = _as_mapping(payload)
    version = _text(data.get("version"))
    path = _text(data.get("path"))
    fields = (
        ("version", version),
        ("path", path),
        ("md5", data.get("md5")),
        ("size", data.get("size")),
    )
    document_list_href = f"{PAGE_KB_DOCUMENTS_PATH}?version={_quote_segment(version)}"
    body = (
        f"<p>{_link(document_list_href, '返回文件列表')}</p>"
        f"{_field_rows(fields)}<h2>正文</h2><pre>{_e(data.get('content'))}</pre>"
    )
    return _page("正式文件详情", body, role=role)


def _render_search(
    payload: object,
    *,
    role: str,
    query: str,
    scope: str,
    version: str,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "hits"):
        hit = _as_mapping(item)
        path = _text(hit.get("path"))
        action = _text(hit.get("action")) or "release"
        if scope == "release":
            href = (
                f"{PAGE_KB_DOCUMENT_DETAIL_PATH.replace('{path:path}', _quote_path(path))}"
                f"?version={_quote_segment(version)}"
            )
        else:
            href = PAGE_DRAFT_FILE_PATH.replace("{path:path}", _quote_path(path))
        rows.append(
            f"<tr><td>{_link(href, path)}</td><td>{_e(action)}</td>"
            f"<td>{_e(hit.get('matches'))}</td><td><pre>{_e(hit.get('snippet'))}</pre></td></tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="4" class="muted">没有匹配结果</td></tr>')
    selected_release = " selected" if scope == "release" else ""
    selected_draft = " selected" if scope == "draft" else ""
    previous = prev_cursors or []
    body = (
        f'<form method="get" action="{PAGE_KB_SEARCH_PATH}">'
        f'<input name="q" value="{_e(query)}" required>'
        f'<select name="scope"><option value="release"{selected_release}>正式版本</option>'
        f'<option value="draft"{selected_draft}>草稿</option></select>'
        f'<input name="version" value="{_e(version)}" placeholder="version">'
        '<button type="submit">搜索</button></form>'
        f"<p>共 {_e(data.get('total'))} 个结果</p>"
        "<table><thead><tr><th>path</th><th>action</th><th>matches</th><th>snippet</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        + _render_pagination(
            data,
            path=PAGE_KB_SEARCH_PATH,
            params={"q": query, "scope": scope, "version": version},
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(data, "hits")),
            total=_total(data),
            page=page,
            notice=notice,
        )
    )
    return _page("知识库搜索", body, role=role)


def _render_publish_confirm(
    payload: object, *, summary: str, csrf: str, role: str, error: str = ""
) -> str:
    draft = _as_mapping(payload)
    files = [_as_mapping(item) for item in _items(draft, "files")]
    counts = {
        action: sum(1 for item in files if _text(item.get("action")) == action)
        for action in ("add", "modify", "delete")
    }
    notice = f'<p class="danger">{_e(error)}</p>' if error else ""
    fields = (
        ("revision", draft.get("revision")),
        ("file_count", len(files)),
        ("add", counts["add"]),
        ("modify", counts["modify"]),
        ("delete", counts["delete"]),
        ("summary", summary),
    )
    body = (
        f"{notice}<p>{_link(PAGE_DRAFT_PATH, '返回待发布页')}</p>"
        f"{_field_rows(fields)}"
        f'<form method="post" action="{PAGE_KB_PUBLISH_CONFIRM_PATH}">'
        f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
        f'<input type="hidden" name="expected_revision" value="{_e(draft.get("revision"))}">'
        f'<input name="summary" value="{_e(summary)}" size="60">'
        f'<p><button type="submit">确认发布</button> {_link(PAGE_DRAFT_PATH, "取消")}</p></form>'
    )
    return _page("确认发布知识库", body, role=role)


def _render_submissions(
    payload: object,
    *,
    role: str,
    csrf: str = "",
    status_filter: str = "pending",
    staged_filter: bool | None = None,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    can_review = role in (_ROLE_ADMIN, _ROLE_OPERATOR)
    for item in _items(data, "submissions"):
        submission = _as_mapping(item)
        submission_id = _text(submission.get("submission_id"))
        link = _link(
            f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}",
            submission_id,
        )
        status = _text(submission.get("status"))
        published = _text(submission.get("published_version"))
        staged = _text(submission.get("staged_at"))
        selectable = can_review and (
            status == "pending" or (status == "accepted" and not published and not staged)
        )
        checkbox = (
            f'<input type="checkbox" name="submission_id" value="{_e(submission_id)}">'
            if selectable
            else ""
        )
        if published:
            stage_text = f"已发布 {published}"
        elif staged:
            stage_text = "待发布"
        else:
            stage_text = ""
        rows.append(
            "<tr>"
            f"<td>{checkbox}</td>"
            f"<td>{link}</td>"
            f"<td>{_e(submission.get('node_id'))}</td>"
            f"<td>{_e(submission.get('base_version'))}</td>"
            f"<td>{_e(status)}</td>"
            f"<td>{_e(stage_text)}</td>"
            f"<td>{_e(submission.get('published_version'))}</td>"
            f"<td>{_e(submission.get('file_count'))}</td>"
            f"<td>{_e(submission.get('summary'))}</td>"
            f"<td>{_e(submission.get('created_at'))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="10" class="muted">暂无提交</td></tr>')

    batch = ""
    if can_review:
        staged_value = (
            "true" if staged_filter is True else "false" if staged_filter is False else ""
        )
        batch = (
            f'<form method="post" action="{PAGE_KB_BATCH_ACTION_PATH}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<input type="hidden" name="status" value="{_e(status_filter)}">'
            f'<input type="hidden" name="staged" value="{_e(staged_value)}">'
            f'<input type="hidden" name="limit" value="{_e(data.get("limit"))}">'
            f'<input type="hidden" name="page" value="{_e(page)}">'
            f'<input type="hidden" name="cursor" value="{_e(cursor or "")}">'
            + "".join(
                f'<input type="hidden" name="prev_cursor" value="{_e(previous)}">'
                for previous in (prev_cursors or [])
            )
            + '<p><label><input type="checkbox" id="submission-select-all"> 全选当前页</label> '
            '<span id="submission-selected-count">已选 0 个</span> '
            '<button id="submission-batch-submit" type="submit" disabled>'
            '批量接受并加入待发布</button> '
            '<span class="muted">勾选“待审核”或“已接受未发布”的提交；'
            '只审核不发布，发布动作仍在“待发布”页手动完成。</span></p>'
        )
    previous = prev_cursors or []
    raw_page_size = data.get("limit")
    page_size = _page_size(raw_page_size if isinstance(raw_page_size, int) else None)
    total = data.get("total")
    pagination = _render_pagination(
        data,
        path=PAGE_KB_SUBMISSIONS_PATH,
        params={
            "status": status_filter,
            "staged": (
                "true" if staged_filter is True else "false" if staged_filter is False else ""
            ),
        },
        current_cursor=cursor,
        prev_cursors=previous,
        count=len(_items(data, "submissions")),
        total=total if isinstance(total, int) else None,
        page=page,
        notice=notice,
    )
    staged_value = (
        "true" if staged_filter is True else "false" if staged_filter is False else ""
    )
    status_links = " ".join(
        _link(
            _page_query(
                path=PAGE_KB_SUBMISSIONS_PATH,
                params={"status": candidate, "staged": staged_value, "limit": page_size},
            ),
            label,
        )
        for candidate, label in (
            ("pending", "待审核"),
            ("accepted", "已接受"),
            ("rejected", "已拒绝"),
            ("all", "全部"),
        )
    )
    body = (
        f"<p>{status_links}</p>"
        f"{batch}"
        "<table><thead><tr><th></th><th>submission_id</th><th>node_id</th>"
        "<th>base_version</th><th>status</th><th>待发布</th><th>published_version</th>"
        "<th>file_count</th><th>summary</th><th>created_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        f"{'</form>' if can_review else ''}{pagination}"
    )
    if can_review:
        body += (
            "<script>"
            'const boxes=[...document.querySelectorAll(\'input[name="submission_id"]\')];'
            "const all=document.getElementById('submission-select-all');"
            "const count=document.getElementById('submission-selected-count');"
            "const submit=document.getElementById('submission-batch-submit');"
            "const form=submit.form;"
            "function sync(){const n=boxes.filter(x=>x.checked).length;"
            "count.textContent=`已选 ${n} 个`;submit.disabled=n===0;"
            "all.checked=boxes.length>0&&n===boxes.length;all.indeterminate=n>0&&n<boxes.length;}"
            "all.addEventListener('change',()=>{boxes.forEach(x=>x.checked=all.checked);sync()});"
            "boxes.forEach(x=>x.addEventListener('change',sync));sync();"
            "form.addEventListener('submit',event=>{"
            "if(form.dataset.submitting==='true'){event.preventDefault();return;}"
            "form.dataset.submitting='true';submit.disabled=true;submit.textContent='提交中…';});"
            "</script>"
            '<p class="muted">接受提交后可继续审核其他提交；全部进入同一份“待发布”草稿后，'
            f'到 <a href="{PAGE_DRAFT_PATH}">待发布</a> 页一次性发布。</p>'
        )
    return _page("提交审核", body, role=role)


def _render_submission_detail(payload: object, *, role: str, csrf: str) -> str:
    submission = _as_mapping(payload)
    submission_id = _text(submission.get("submission_id"))
    staged_at = _text(submission.get("staged_at"))
    published = _text(submission.get("published_version"))
    overview = _field_rows(
        (
            ("submission_id", submission.get("submission_id")),
            ("node_id", submission.get("node_id")),
            ("base_version", submission.get("base_version")),
            ("status", submission.get("status")),
            ("summary", submission.get("summary")),
            ("created_at", submission.get("created_at")),
            ("reviewed_at", submission.get("reviewed_at")),
            ("reviewed_by", submission.get("reviewed_by")),
            ("review_comment", submission.get("review_comment")),
            ("staged_at", submission.get("staged_at")),
            ("staged_revision", submission.get("staged_revision")),
            ("published_version", submission.get("published_version")),
        )
    )

    files: list[str] = []
    for item in _items(submission, "files"):
        file_item = _as_mapping(item)
        files.append(
            "<tr>"
            f"<td>{_e(file_item.get('path'))}</td>"
            f"<td>{_e(file_item.get('action'))}</td>"
            f"<td>{_e(file_item.get('bytes'))}</td>"
            f"<td>{_e(file_item.get('md5'))}</td>"
            "</tr>"
        )
    if not files:
        files.append('<tr><td colspan="4" class="muted">没有文件变化</td></tr>')

    actions = ""
    status = _text(submission.get("status"))
    review_action = f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}/review"
    apply_action = f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}/apply"
    if role in (_ROLE_ADMIN, _ROLE_OPERATOR) and status == "pending":
        actions = (
            "<h2>审核</h2>"
            f'<form method="post" action="{_e(review_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            '<p><input name="comment" placeholder="审核意见（可选）" size="60"></p>'
            '<input type="hidden" name="status" value="accepted">'
            '<input type="hidden" name="stage" value="true">'
            '<p><button type="submit">接受并加入待发布</button></p>'
            "</form>"
            f'<form class="inline" method="post" action="{_e(review_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            '<input type="hidden" name="status" value="accepted">'
            '<input type="hidden" name="stage" value="false">'
            '<button type="submit">仅接受，稍后加入待发布</button>'
            "</form>"
            f'<form class="inline" method="post" action="{_e(review_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            '<input type="hidden" name="status" value="rejected">'
            '<button type="submit">拒绝提交</button>'
            "</form>"
        )
    elif role in (_ROLE_ADMIN, _ROLE_OPERATOR) and status == "accepted":
        if published:
            actions = (
                "<h2>发布状态</h2>"
                f"<p>该提交已随 <code>{_e(published)}</code> 发布。</p>"
            )
        elif staged_at:
            actions = (
                "<h2>发布状态</h2>"
                f"<p>已加入待发布草稿（revision {_e(submission.get('staged_revision'))}），"
                f"等待管理员发布。{_link(PAGE_DRAFT_PATH, '去待发布页发布')}</p>"
            )
        else:
            actions = (
                "<h2>加入待发布</h2>"
                f'<form method="post" action="{_e(apply_action)}">'
                f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
                '<p><button type="submit">加入待发布草稿</button></p>'
                "</form>"
            )
    elif status == "rejected":
        actions = "<h2>发布状态</h2><p>该提交已被拒绝，不会进入发布。</p>"

    body = (
        f"<p>{_link(PAGE_KB_SUBMISSIONS_PATH, '返回提交列表')}</p>"
        f"{overview}"
        "<h2>文件变化</h2>"
        "<table><thead><tr><th>path</th><th>action</th><th>bytes</th><th>md5</th>"
        f"</tr></thead><tbody>{''.join(files)}</tbody></table>"
        f"{actions}"
    )
    return _page("提交详情", body, role=role)


def _render_draft(
    payload: object,
    *,
    role: str,
    csrf: str,
    staged_submissions: list[object] | None = None,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    notice: str = "",
    page: int = 1,
) -> str:
    draft = _as_mapping(payload)
    revision = _text(draft.get("revision"))
    overview = _field_rows(
        (
            ("base_version", draft.get("base_version")),
            ("revision", revision),
            ("updated_by", draft.get("updated_by")),
            ("updated_at", draft.get("updated_at")),
        )
    )

    rows: list[str] = []
    for item in _items(draft, "files"):
        file_item = _as_mapping(item)
        path = _text(file_item.get("path"))
        link = _link(f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}", path)
        rows.append(
            "<tr>"
            f"<td>{link}</td>"
            f"<td>{_e(file_item.get('action'))}</td>"
            f"<td>{_e(file_item.get('size'))}</td>"
            f"<td>{_e(file_item.get('updated_at'))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="4" class="muted">草稿为空</td></tr>')

    publish = ""
    if role == _ROLE_ADMIN:
        publish = (
            "<h2>发布草稿</h2>"
            f'<form method="get" action="{PAGE_KB_PUBLISH_CONFIRM_PATH}">'
            '<p><input name="summary" placeholder="版本说明" size="60"></p>'
            '<p><button type="submit">发布该草稿为正式版本</button></p>'
            "</form>"
        )

    create = ""
    if role == _ROLE_ADMIN:
        create = (
            "<h2>新建文件</h2>"
            f'<form method="post" action="{PAGE_DRAFT_CREATE_PATH}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<input type="hidden" name="expected_revision" value="{_e(revision)}">'
            '<p><input name="path" placeholder="docs/example.md" size="60" required></p>'
            '<p><textarea name="content" placeholder="文件内容"></textarea></p>'
            '<p><button type="submit">新建文件</button></p>'
            "</form>"
        )
    staged_rows: list[str] = []
    for item in staged_submissions or []:
        submission = _as_mapping(item)
        submission_id = _text(submission.get("submission_id"))
        submission_link = _link(
            f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}", submission_id
        )
        staged_rows.append(
            "<tr>"
            f"<td>{submission_link}</td>"
            f"<td>{_e(submission.get('node_id'))}</td>"
            f"<td>{_e(submission.get('file_count'))}</td>"
            f"<td>{_e(submission.get('staged_revision'))}</td>"
            f"<td>{_e(submission.get('summary'))}</td>"
            "</tr>"
        )
    if not staged_rows:
        staged_rows.append(
            '<tr><td colspan="5" class="muted">还没有提交加入待发布；'
            f'去{_link(PAGE_KB_SUBMISSIONS_PATH, "提交审核")}接受提交。</td></tr>'
        )

    previous = prev_cursors or []
    refresh_href = _page_query(
        path=PAGE_DRAFT_PATH, params={"limit": draft.get("limit")}, page=page
    )
    body = (
        "<p>这里就是“待发布”版本：可以连续审核多个提交，全部并入同一份草稿；"
        "确认无误后再点发布。</p>"
        f'<p>{_link(refresh_href, "刷新草稿")}</p>'
        f"{overview}"
        "<h2>已纳入待发布的提交</h2>"
        "<table><thead><tr><th>submission_id</th><th>node_id</th><th>file_count</th>"
        "<th>staged_revision</th><th>summary</th>"
        f"</tr></thead><tbody>{''.join(staged_rows)}</tbody></table>"
        f"{publish}"
        f"{create}"
        "<h2>草稿文件</h2>"
        "<table><thead><tr><th>path</th><th>action</th><th>size</th><th>updated_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        + _render_pagination(
            draft,
            path=PAGE_DRAFT_PATH,
            params={},
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(draft, "files")),
            total=_total(draft),
            page=page,
            notice=notice,
        )
    )
    return _page("待发布", body, role=role)


def _render_draft_file(payload: object, *, role: str, revision: object, csrf: str) -> str:
    file_item = _as_mapping(payload)
    path = _text(file_item.get("path"))
    overview = _field_rows(
        (
            ("path", path),
            ("action", file_item.get("action")),
            ("md5", file_item.get("md5")),
            ("size", file_item.get("size")),
            ("updated_at", file_item.get("updated_at")),
            ("revision", revision),
        )
    )
    content = _text(file_item.get("content"))
    actions = ""
    if role == _ROLE_ADMIN and _text(file_item.get("action")) != "delete":
        save_action = f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}"
        delete_action = f"{PAGE_DRAFT_PATH}/delete/{_quote_path(path)}"
        actions = (
            "<h2>编辑</h2>"
            f'<form method="post" action="{_e(save_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<textarea name="content">{_e(content)}</textarea>'
            f'<input type="hidden" name="expected_revision" value="{_e(revision)}">'
            '<p><button type="submit">保存文件</button></p>'
            "</form>"
            "<h2>删除</h2>"
            f'<form method="post" action="{_e(delete_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<input type="hidden" name="expected_revision" value="{_e(revision)}">'
            '<button type="submit">删除文件</button>'
            "</form>"
        )
    elif _text(file_item.get("action")) == "delete":
        actions = '<p class="danger">该文件已标记删除，不能编辑正文。</p>'
    else:
        actions = f"<pre>{_e(content)}</pre>"
    body = f"<p>{_link(PAGE_DRAFT_PATH, '返回草稿')}</p>{overview}{actions}"
    return _page("草稿文件", body, role=role)


def _render_nodes(payload: object, *, role: str) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "nodes"):
        node = _as_mapping(item)
        node_id = _text(node.get("node_id"))
        link = _link(f"{PAGE_KB_NODES_PATH}/{_quote_segment(node_id)}", node_id)
        rows.append(
            "<tr>"
            f"<td>{link}</td>"
            f"<td>{_e(node.get('name'))}</td>"
            f"<td>{_e(node.get('applied_version'))}</td>"
            f"<td>{_e(node.get('latest_version'))}</td>"
            f"<td>{_e(node.get('last_status'))}</td>"
            f"<td>{_e(node.get('last_error_code'))}</td>"
            f"<td>{_e(node.get('last_sync_at'))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="7" class="muted">暂无知识库节点</td></tr>')
    body = (
        '<p><a href="/admin/kb/nodes">刷新列表</a></p>'
        "<table><thead><tr><th>node_id</th><th>name</th><th>applied_version</th>"
        "<th>latest_version</th><th>last_status</th><th>last_error_code</th>"
        "<th>last_sync_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _page("分发状态", body, role=role)


def _render_node_detail(payload: object, *, role: str) -> str:
    data = _as_mapping(payload)
    node = _as_mapping(data.get("node"))
    status = _as_mapping(data.get("status"))
    last_error = _as_mapping(status.get("last_error"))

    node_rows = _field_rows(
        (
            ("node_id", node.get("node_id")),
            ("name", node.get("name")),
            ("enabled", node.get("enabled")),
            ("created_at", node.get("created_at")),
            ("applied_version", status.get("applied_version")),
            ("latest_version", status.get("latest_version")),
            ("update_available", status.get("update_available")),
            ("last_status", status.get("last_status")),
            ("last_check_at", status.get("last_check_at")),
            ("last_sync_at", status.get("last_sync_at")),
            ("last_error_code", status.get("last_error_code")),
            ("last_error", json.dumps(last_error, ensure_ascii=False, sort_keys=True)),
        )
    )

    events: list[str] = []
    for item in _items(data, "events"):
        event = _as_mapping(item)
        events.append(
            "<tr>"
            f"<td>{_e(event.get('created_at'))}</td>"
            f"<td>{_e(event.get('kind'))}</td>"
            f"<td>{_e(event.get('from_version'))}</td>"
            f"<td>{_e(event.get('to_version'))}</td>"
            f"<td>{_e(event.get('status'))}</td>"
            f"<td>{_e(event.get('error_code'))}</td>"
            f"<td>{_e(event.get('request_id'))}</td>"
            "</tr>"
        )
    if not events:
        events.append('<tr><td colspan="7" class="muted">暂无同步事件</td></tr>')

    body = (
        f"<p>{_link(PAGE_KB_NODES_PATH, '返回分发状态')}</p>"
        f"{node_rows}"
        "<h2>最近同步事件</h2>"
        "<table><thead><tr><th>created_at</th><th>kind</th><th>from_version</th>"
        "<th>to_version</th><th>status</th><th>error_code</th><th>request_id</th>"
        f"</tr></thead><tbody>{''.join(events)}</tbody></table>"
    )
    return _page("节点分发详情", body, role=role)


# --------------------------------------------------------------- 客户端管理页


def _client_state_text(client: Mapping[str, object]) -> str:
    if client.get("enabled") is not True:
        return "已停用"
    return "在线" if client.get("online") is True else "离线"


def _render_clients(
    payload: object,
    *,
    role: str,
    csrf: str,
    code: str | None = None,
    created_name: str | None = None,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "clients"):
        client = _as_mapping(item)
        node_id = _text(client.get("node_id"))
        name = _text(client.get("name")) or "（未命名）"
        detail = _link(f"{PAGE_CLIENTS_PATH}/{_quote_segment(node_id)}", name)
        toggle = ""
        if role == _ROLE_ADMIN:
            enabled = client.get("enabled") is True
            action = f"{PAGE_CLIENTS_PATH}/{_quote_segment(node_id)}"
            toggle = (
                f'<form class="inline" method="post" action="{_e(action)}">'
                f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
                f'<input type="hidden" name="enabled" value="{_e("false" if enabled else "true")}">'
                f'<button type="submit">{"停用" if enabled else "启用"}</button>'
                "</form>"
            )
        rows.append(
            "<tr>"
            f"<td>{_e(_client_state_text(client))}</td>"
            f"<td>{detail}</td>"
            f"<td>{_e(node_id)}</td>"
            f"<td>{_e('启用' if client.get('enabled') is True else '停用')}</td>"
            f"<td>{_e(client.get('client_version'))}</td>"
            f"<td>{_e(client.get('last_seen_at'))}</td>"
            f"<td>{_e(client.get('applied_version'))}</td>"
            f"<td>{_e(client.get('latest_version'))}</td>"
            f"<td>{_e(client.get('last_status'))}</td>"
            f"<td>{toggle}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="10" class="muted">暂无客户端</td></tr>')

    create = ""
    if role == _ROLE_ADMIN:
        create = (
            "<h2>新建客户端</h2>"
            f'<form method="post" action="{PAGE_CLIENTS_PATH}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            '<p><input name="name" placeholder="例如：张三-笔记本" size="40" required> '
            '<input name="ttl_hours" type="number" min="1" max="168" value="24"'
            ' style="width:6rem"> 小时</p>'
            '<p><button type="submit">签发激活码</button></p>'
            "</form>"
            '<p class="muted">激活码只显示一次；终端用 '
            "`coglink-client init --enrollment-code-file` 兑换后，"
            "才得到 node_id 与 client_token。</p>"
        )

    code_block = ""
    if code:
        code_block = (
            "<h2>激活码（只显示一次）</h2>"
            f"<p>客户端：{_e(created_name or '')}</p>"
            f"<pre>{_e(code)}</pre>"
            '<p class="muted">把激活码安全发给终端用户；不要放进群聊、仓库或普通邮件。</p>'
        )

    previous = prev_cursors or []
    total_value = data.get("total")
    body = (
        f"{code_block}"
        f"{create}"
        "<h2>客户端列表</h2>"
        "<table><thead><tr><th>状态</th><th>名称</th><th>node_id</th><th>启用</th>"
        "<th>客户端版本</th><th>最近连接</th><th>知识库版本</th><th>中心最新</th>"
        "<th>最近同步</th><th>操作</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        + _render_pagination(
            data,
            path=PAGE_CLIENTS_PATH,
            params={},
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(data, "clients")),
            total=total_value if isinstance(total_value, int) else None,
            page=page,
            notice=notice,
        )
    )
    return _page("客户端", body, role=role)


def _render_client_detail(payload: object, *, role: str, csrf: str) -> str:
    data = _as_mapping(payload)
    client = _as_mapping(data.get("client"))
    status = _as_mapping(data.get("status"))
    node_id = _text(client.get("node_id"))
    overview = _field_rows(
        (
            ("node_id", node_id),
            ("名称", client.get("name")),
            ("状态", _client_state_text(client)),
            ("启用", "是" if client.get("enabled") is True else "否"),
            ("在线", "是" if client.get("online") is True else "否"),
            ("客户端版本", client.get("client_version")),
            ("最近连接", client.get("last_seen_at")),
            ("创建时间", client.get("created_at")),
            ("知识库已应用版本", status.get("applied_version")),
            ("中心最新版本", status.get("latest_version")),
            ("可更新", "是" if status.get("update_available") is True else "否"),
            ("最近同步状态", status.get("last_status")),
            ("最近检查", status.get("last_check_at")),
            ("最近同步", status.get("last_sync_at")),
            ("最近错误码", status.get("last_error_code")),
        )
    )

    events: list[str] = []
    for item in _items(data, "events"):
        event = _as_mapping(item)
        events.append(
            "<tr>"
            f"<td>{_e(event.get('created_at'))}</td>"
            f"<td>{_e(event.get('kind'))}</td>"
            f"<td>{_e(event.get('from_version'))}</td>"
            f"<td>{_e(event.get('to_version'))}</td>"
            f"<td>{_e(event.get('status'))}</td>"
            f"<td>{_e(event.get('error_code'))}</td>"
            "</tr>"
        )
    if not events:
        events.append('<tr><td colspan="6" class="muted">暂无同步事件</td></tr>')

    actions = ""
    if role == _ROLE_ADMIN:
        update_action = f"{PAGE_CLIENTS_PATH}/{_quote_segment(node_id)}"
        delete_action = f"{PAGE_CLIENTS_PATH}/{_quote_segment(node_id)}/delete"
        currently_enabled = client.get("enabled") is True
        toggle_value = "false" if currently_enabled else "true"
        toggle_label = "停用该客户端" if currently_enabled else "启用该客户端"
        actions = (
            "<h2>改名</h2>"
            f'<form method="post" action="{_e(update_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<p><input name="name" value="{_e(client.get("name"))}" size="40" required></p>'
            '<p><button type="submit">保存名称</button></p>'
            "</form>"
            "<h2>启用 / 停用</h2>"
            f'<form class="inline" method="post" action="{_e(update_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<input type="hidden" name="enabled" value="{_e(toggle_value)}">'
            f'<button type="submit">{_e(toggle_label)}</button>'
            "</form>"
            "<h2>删除</h2>"
            f'<form method="post" action="{_e(delete_action)}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            '<p class="muted">删除后 token 立即失效、在线连接断开；提交与审计历史保留。</p>'
            '<p><button type="submit">确认删除客户端</button></p>'
            "</form>"
        )

    body = (
        f"<p>{_link(PAGE_CLIENTS_PATH, '返回客户端列表')}</p>"
        f"{overview}"
        f"{actions}"
        "<h2>最近同步事件</h2>"
        "<table><thead><tr><th>created_at</th><th>kind</th><th>from_version</th>"
        "<th>to_version</th><th>status</th><th>error_code</th>"
        f"</tr></thead><tbody>{''.join(events)}</tbody></table>"
    )
    return _page("客户端详情", body, role=role)


# --------------------------------------------------------------- 设备管理页


_DEVICE_STATES = ("active", "reset_required", "disabled", "purged")


def _days_text(value: object) -> str:
    return "从未连接" if value is None else f"{_text(value)} 天"


def _devices_url(*, sort: str, order: str, state: str, limit: int) -> str:
    query = f"sort={quote(sort, safe='')}&order={quote(order, safe='')}&limit={limit}"
    if state:
        query += f"&state={quote(state, safe='')}"
    return f"{PAGE_DEVICES_PATH}?{query}"


def _render_quota(quota: Mapping[str, object]) -> str:
    maximum = quota.get("devices_max")
    used = quota.get("devices_used")
    if _text(maximum) in ("", "0"):
        return '<p class="muted">设备配额：不限</p>'
    level = "已达水位（≥80%）" if quota.get("warning") is True else "正常"
    css = "warn" if quota.get("warning") is True else "muted"
    return f'<p class="{css}">设备配额：{_e(used)} / {_e(maximum)}（{_e(level)}）</p>'


def _render_devices(
    payload: object,
    *,
    role: str,
    quota: Mapping[str, object],
    sort: str,
    order: str,
    state: str,
    cursor: str | None = None,
    prev_cursors: list[str] | None = None,
    page: int = 1,
    notice: str = "",
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "devices"):
        device = _as_mapping(item)
        device_id = _text(device.get("device_id"))
        actions = ""
        if role == _ROLE_ADMIN and _text(device.get("state")) != "purged":
            href = PAGE_DEVICE_RESET_PATH.replace("{device_id}", _quote_segment(device_id))
            actions = _link(href, "重置身份（需确认）")
        rows.append(
            "<tr>"
            f"<td>{_e(device_id)}</td>"
            f"<td>{_e(device.get('device_code'))}</td>"
            f"<td>{_e(device.get('name'))}</td>"
            f"<td>{_e(device.get('state'))}</td>"
            f"<td>{_e('在线' if device.get('online') else '离线')}</td>"
            f"<td>{_e(_days_text(device.get('days_since_seen')))}</td>"
            f"<td>{_e(device.get('last_seen_at'))}</td>"
            f"<td>{_e(device.get('created_at'))}</td>"
            f"<td>{actions}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="9" class="muted">暂无设备</td></tr>')

    raw_page_size = data.get("limit")
    page_size = _page_size(raw_page_size if isinstance(raw_page_size, int) else None)
    filters = " ".join(
        _link(
            _devices_url(sort=sort, order=order, state=candidate, limit=page_size),
            "全部" if candidate == "" else candidate,
        )
        for candidate in ("", *_DEVICE_STATES)
    )
    purge = ""
    if role == _ROLE_ADMIN:
        purge = f"<p>{_link(PAGE_DEVICE_PURGE_PATH, '清理设备（两步：先看清单再执行）')}</p>"
    previous = prev_cursors or []
    page_params = {"sort": sort, "order": order, "state": state}
    total_value = data.get("total")
    oldest_first = _link(
        _devices_url(sort="last_seen_at", order="asc", state=state, limit=page_size),
        "最久未连在前",
    )
    newest_first = _link(
        _devices_url(sort="last_seen_at", order="desc", state=state, limit=page_size),
        "最近连接在前",
    )
    body = (
        f"{_render_quota(quota)}"
        "<p>排序："
        f"{oldest_first} {newest_first}"
        f"</p><p>状态过滤：{filters}</p>{purge}"
        "<table><thead><tr><th>device_id</th><th>device_code</th><th>name</th>"
        "<th>state</th><th>在线</th><th>days_since_seen</th><th>last_seen_at</th>"
        "<th>created_at</th><th>操作</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        + _render_pagination(
            data,
            path=PAGE_DEVICES_PATH,
            params=page_params,
            current_cursor=cursor,
            prev_cursors=previous,
            count=len(_items(data, "devices")),
            total=total_value if isinstance(total_value, int) else None,
            page=page,
            notice=notice,
        )
    )
    return _page("设备管理", body, role=role)


def _render_device_reset(device_id: str, *, role: str, csrf: str) -> str:
    action = PAGE_DEVICE_RESET_PATH.replace("{device_id}", _quote_segment(device_id))
    body = (
        f"<p>{_link(PAGE_DEVICES_PATH, '返回设备列表')}</p>"
        f'<p class="warn">即将重置 {_e(device_id)} 的身份：该设备下次注册会收到 '
        f"E_DEVICE_RESET，需要重新申领。</p>"
        f'<form method="post" action="{_e(action)}">'
        f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
        '<p><input name="reason" placeholder="重置原因（必填）" size="60" required></p>'
        '<p><button type="submit">确认重置身份</button></p>'
        "</form>"
    )
    return _page("重置设备身份", body, role=role)


def _render_device_result(title: str, message: str, *, role: str) -> str:
    body = f'<p>{_link(PAGE_DEVICES_PATH, "返回设备列表")}</p><p class="warn">{_e(message)}</p>'
    return _page(title, body, role=role)


def _render_purge_form(*, role: str, csrf: str) -> str:
    options = "".join(
        f'<option value="{_e(state)}">{_e(state)}</option>' for state in _DEVICE_STATES
    )
    body = (
        f"<p>{_link(PAGE_DEVICES_PATH, '返回设备列表')}</p>"
        "<p>第一步：按条件预览将被清理的设备清单；确认后才执行。</p>"
        f'<form method="post" action="{PAGE_DEVICE_PURGE_PATH}">'
        f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
        '<p>超过天数：<input name="older_than_days" type="number" min="1" value="90"></p>'
        f'<p>状态：<select name="state">{options}</select></p>'
        '<p><input name="reason" placeholder="清理原因（必填）" size="60" required></p>'
        '<p><button type="submit" name="step" value="preview">预览清理清单</button></p>'
        "</form>"
    )
    return _page("清理设备", body, role=role)


def _purge_fingerprint(*, older_than_days: str, state: str, reason: str, cursor: str | None) -> str:
    return json.dumps(
        {
            "cursor": cursor or "",
            "older_than_days": older_than_days,
            "reason": reason,
            "state": state,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _purge_gc(now: float) -> None:
    expired = [token for token, (until, _) in _PURGE_PENDING.items() if until <= now]
    for token in expired:
        _PURGE_PENDING.pop(token, None)
    used_expired = [token for token, until in _PURGE_USED.items() if until <= now]
    for token in used_expired:
        _PURGE_USED.pop(token, None)


def _issue_purge_token(fingerprint: str) -> str:
    now = time.monotonic()
    _purge_gc(now)
    token = secrets.token_urlsafe(32)
    _PURGE_PENDING[token] = (now + _PURGE_CONFIRM_TTL_SECONDS, fingerprint)
    return token


def _consume_purge_token(token: str, fingerprint: str) -> tuple[bool, str | None]:
    """消费一次性令牌。返回 (ok, error_code)。"""
    now = time.monotonic()
    _purge_gc(now)
    if not token:
        return False, "E_INVALID_PARAMS"
    if token in _PURGE_USED:
        return False, "E_AUTH_FORBIDDEN"
    pending = _PURGE_PENDING.get(token)
    if pending is None:
        return False, "E_INVALID_PARAMS"
    _PURGE_PENDING.pop(token, None)
    until, expected = pending
    _PURGE_USED[token] = until
    if until <= now or expected != fingerprint:
        return False, "E_INVALID_PARAMS"
    return True, None


def _render_purge_preview(
    payload: object,
    *,
    role: str,
    csrf: str,
    older_than_days: str,
    state: str,
    reason: str,
    confirm_token: str | None,
    cursor: str | None = None,
) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "affected"):
        affected = _as_mapping(item)
        rows.append(
            "<tr>"
            f"<td>{_e(affected.get('device_code'))}</td>"
            f"<td>{_e(affected.get('last_seen_at'))}</td>"
            f"<td>{_e(_days_text(affected.get('days_since_seen')))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="3" class="muted">没有命中设备</td></tr>')
    summary = (
        f"命中 {_e(data.get('matched'))} 台；在线跳过 {_e(data.get('skipped_online'))} 台；"
        f"本页列出 {_e(len(_items(data, 'affected')))} 台。"
    )
    confirm = ""
    if _items(data, "affected") and confirm_token:
        cursor_field = f'<input type="hidden" name="cursor" value="{_e(cursor)}">' if cursor else ""
        confirm = (
            "<h2>第二步：确认执行</h2>"
            f'<form method="post" action="{PAGE_DEVICE_PURGE_PATH}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<input type="hidden" name="older_than_days" value="{_e(older_than_days)}">'
            f'<input type="hidden" name="state" value="{_e(state)}">'
            f'<input type="hidden" name="reason" value="{_e(reason)}">'
            f'<input type="hidden" name="confirm_token" value="{_e(confirm_token)}">'
            f"{cursor_field}"
            '<input type="hidden" name="step" value="apply">'
            '<p><button type="submit">确认执行清理</button></p>'
            "</form>"
        )
    body = (
        f"<p>{_link(PAGE_DEVICES_PATH, '返回设备列表')}</p>"
        f'<p class="warn">{summary}</p>'
        "<table><thead><tr><th>device_code</th><th>last_seen_at</th><th>days_since_seen</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        f"{confirm}"
    )
    return _page("清理预览", body, role=role)


def _render_purge_result(payload: object, *, role: str) -> str:
    data = _as_mapping(payload)
    body = (
        f"<p>{_link(PAGE_DEVICES_PATH, '返回设备列表')}</p>"
        f'<p class="warn">已清理 {_e(data.get("purged"))} 台；'
        f"在线跳过 {_e(data.get('skipped_online'))} 台。</p>"
    )
    return _page("清理结果", body, role=role)


def _positive_int(raw: str | None, *, fallback: int) -> int | None:
    if raw is None or raw == "":
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


# --------------------------------------------------------------- 页面写操作


async def _write_action(
    request: Request,
    *,
    method: str,
    api_path: str,
    body: Mapping[str, object],
    success_path: str,
    back_href: str,
    back_label: str,
    conflict_content: str | None = None,
    conflict_reload_href: str | None = None,
) -> Response:
    client = AdminPageClient(cast(ASGIApp, request.app))
    status, payload = await client.request(
        method, api_path, headers=_forward_headers(request), json_body=body
    )
    if 200 <= status < 300:
        return RedirectResponse(success_path, status_code=303)
    error = _as_mapping(_as_mapping(payload).get("error"))
    if (
        status == 409
        and _text(error.get("code")) == "E_KB_REVISION_CONFLICT"
        and conflict_content is not None
        and conflict_reload_href is not None
    ):
        return _revision_conflict_page(
            payload,
            content=conflict_content,
            reload_href=conflict_reload_href,
        )
    return _error_page(status, payload, back_href=back_href, back_label=back_label)


def _revision_conflict_page(
    payload: object, *, content: str, reload_href: str, role: str | None = None
) -> HTMLResponse:
    error = _as_mapping(_as_mapping(payload).get("error"))
    details = _as_mapping(error.get("details"))
    revision_fields = (
        ("expected_revision", details.get("expected_revision")),
        ("actual_revision", details.get("actual_revision")),
    )
    body = (
        f'<p class="danger">{_e(error.get("message") or "草稿 revision 冲突")}</p>'
        f"{_field_rows(revision_fields)}"
        f'<p><a href="{_e(reload_href)}">重新加载草稿</a></p>'
        f"<p>本次提交内容（仅当前页面保留）</p><textarea readonly>{_e(content)}</textarea>"
    )
    return HTMLResponse(_page("草稿 revision 冲突", body, role=role), status_code=409)


def _required_revision(form: Mapping[str, str]) -> int | None:
    raw = form.get("expected_revision")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


def build_pages_router() -> APIRouter:
    """挂页面路由；数据只从同进程的 Admin API 取。"""
    router = APIRouter()

    @router.get(PAGE_HOME_PATH)
    async def home(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, _ = await client.get(ADMIN_ME_PATH, headers=_forward_headers(request))
        if status == 401:
            return RedirectResponse(_login_url(request), status_code=302)
        return RedirectResponse(PAGE_TASKS_PATH, status_code=302)

    @router.get(PAGE_LOGIN_PATH, response_class=HTMLResponse)
    async def login_page(request: Request, next: str | None = None) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, _ = await client.get(ADMIN_ME_PATH, headers=_forward_headers(request))
        target = _safe_next(next)
        if status == 200:
            return RedirectResponse(target, status_code=303)
        return HTMLResponse(_render_login(next_path=target))

    @router.post(PAGE_LOGIN_PATH)
    async def login_action(request: Request) -> Response:
        form = await _form(request)
        target = _safe_next(form.get("next"))
        username = form.get("username", "")
        password = form.get("password", "")
        if not username or not password:
            return HTMLResponse(
                _render_login(next_path=target, username=username, error="用户名和密码不能为空"),
                status_code=400,
            )
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, payload, cookies = await client.login(username, password)
        if status != 200:
            error = _as_mapping(_as_mapping(payload).get("error"))
            message = _text(error.get("message")) or "登录失败"
            return HTMLResponse(
                _render_login(next_path=target, username=username, error=message),
                status_code=status,
            )
        response = RedirectResponse(target, status_code=303)
        for cookie in cookies:
            response.headers.append("set-cookie", cookie)
        return response

    @router.get(PAGE_TASKS_PATH, response_class=HTMLResponse)
    async def tasks_page(
        request: Request,
        task_status: str | None = Query(None, alias="status"),
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, role_status, role_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                role_status,
                role_payload,
                request,
                back_href=PAGE_TASKS_PATH,
                back_label="返回任务列表",
            )
        page_size = _requested_page_size(limit)
        status, payload, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_TASKS_PATH,
            headers=_forward_headers(request),
            params={
                "limit": str(page_size),
                **({"status": task_status} if task_status else {}),
            },
            page=page,
            cursor=cursor,
        )
        if status != 200:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_TASKS_PATH,
                back_label="返回任务列表",
            )
        return HTMLResponse(
            _render_tasks(
                payload,
                role=role,
                status_filter=task_status,
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.get(PAGE_TASK_DETAIL_PATH, response_class=HTMLResponse)
    async def task_detail(task_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, role_status, role_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                role_status,
                role_payload,
                request,
                back_href=PAGE_TASKS_PATH,
                back_label="返回任务列表",
            )
        status, payload = await client.get(
            ADMIN_TASK_DETAIL_PATH.format(task_id=quote(task_id, safe="")),
            headers=_forward_headers(request),
        )
        if status != 200:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_TASKS_PATH,
                back_label="返回任务列表",
            )
        return HTMLResponse(_render_task_detail(payload, role=role))

    # ------------------------------------------------------------ 设备页面

    @router.get(PAGE_DEVICES_PATH, response_class=HTMLResponse)
    async def devices_page(
        request: Request,
        sort: str = "last_seen_at",
        order: str = "desc",
        state: str | None = None,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        page_size = _requested_page_size(limit)
        params = {"sort": sort, "order": order, "limit": str(page_size)}
        if state:
            params["state"] = state
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_DEVICES_PATH,
            headers=_forward_headers(request),
            params=params,
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        quota: Mapping[str, object] = {}
        overview_status, overview = await client.get(
            ADMIN_OVERVIEW_PATH, headers=_forward_headers(request)
        )
        if overview_status == 200:
            quota = _as_mapping(_as_mapping(overview).get("quota"))
        return HTMLResponse(
            _render_devices(
                data,
                role=role,
                quota=quota,
                sort=sort,
                order=order,
                state=state or "",
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.get(PAGE_DEVICE_RESET_PATH, response_class=HTMLResponse)
    async def device_reset_page(device_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        if role != _ROLE_ADMIN:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "只有 admin 可以重置设备身份"),
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        return HTMLResponse(_render_device_reset(device_id, role=role, csrf=_csrf_token(request)))

    @router.post(PAGE_DEVICE_RESET_PATH)
    async def device_reset_action(device_id: str, request: Request) -> Response:
        form = await _form(request)
        reason = form.get("reason", "").strip()
        if not reason:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "重置原因必填"),
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        client = AdminPageClient(cast(ASGIApp, request.app))
        api_path = ADMIN_DEVICE_RESET_PATH.replace("{device_id}", _quote_segment(device_id))
        status, payload = await client.request(
            "POST",
            api_path,
            headers=_forward_headers(request),
            json_body={"reason": reason},
        )
        if not 200 <= status < 300:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        device_code = _text(_as_mapping(payload).get("device_code"))
        return HTMLResponse(
            _render_device_result(
                "重置完成",
                f"设备 {device_code or device_id} 已重置，下次注册需重新申领。",
                role=_ROLE_ADMIN,
            )
        )

    @router.get(PAGE_DEVICE_PURGE_PATH, response_class=HTMLResponse)
    async def purge_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        if role != _ROLE_ADMIN:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "只有 admin 可以清理设备"),
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        return HTMLResponse(_render_purge_form(role=role, csrf=_csrf_token(request)))

    @router.post(PAGE_DEVICE_PURGE_PATH)
    async def purge_action(request: Request) -> Response:
        form = await _form(request)
        older_raw = form.get("older_than_days", "90")
        older = _positive_int(older_raw, fallback=90)
        state = form.get("state", "active") or "active"
        reason = form.get("reason", "").strip()
        if older is None:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "older_than_days 必须是 ≥1 的整数"),
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        if not reason:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "清理原因必填"),
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        step = form.get("step", "preview")
        cursor = form.get("cursor") or None
        fingerprint = _purge_fingerprint(
            older_than_days=str(older), state=state, reason=reason, cursor=cursor
        )
        if step == "apply":
            ok, code = _consume_purge_token(form.get("confirm_token", ""), fingerprint)
            if not ok:
                status = 403 if code == "E_AUTH_FORBIDDEN" else 400
                message = (
                    "确认令牌无效、已过期或已使用"
                    if status == 403
                    else "缺少或无效的清理确认令牌，请先预览"
                )
                return _error_page(
                    status,
                    _synthetic_error(code or "E_INVALID_PARAMS", message),
                    back_href=PAGE_DEVICES_PATH,
                    back_label="返回设备列表",
                )
        body: dict[str, object] = {
            "older_than_days": older,
            "state": [state],
            "reason": reason,
            "dry_run": step != "apply",
        }
        if cursor:
            body["cursor"] = cursor
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, payload = await client.request(
            "POST",
            ADMIN_DEVICE_PURGE_PATH,
            headers=_forward_headers(request),
            json_body=body,
        )
        if not 200 <= status < 300:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_DEVICES_PATH,
                back_label="返回设备列表",
            )
        role, _, _ = await _current_role(client, request)
        if step == "apply":
            return HTMLResponse(_render_purge_result(payload, role=role or _ROLE_ADMIN))
        confirm_token = _issue_purge_token(fingerprint)
        return HTMLResponse(
            _render_purge_preview(
                payload,
                role=role or _ROLE_ADMIN,
                csrf=_csrf_token(request),
                older_than_days=str(older),
                state=state,
                reason=reason,
                confirm_token=confirm_token,
                cursor=cursor,
            )
        )

    # ------------------------------------------------------------ 版本页面

    @router.get(PAGE_KB_RELEASES_PATH, response_class=HTMLResponse)
    async def releases_page(
        request: Request,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        page_size = _requested_page_size(limit)
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_KB_RELEASES_PATH,
            headers=_forward_headers(request),
            params={"limit": str(page_size)},
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        return HTMLResponse(
            _render_releases(
                data,
                role=role,
                csrf=_csrf_token(request),
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.get(PAGE_KB_RELEASE_DETAIL_PATH, response_class=HTMLResponse)
    async def release_detail(
        version: str, request: Request, from_: str | None = Query(None, alias="from")
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )

        detail_path = ADMIN_KB_RELEASE_DETAIL_PATH.format(version=_quote_segment(version))
        detail_status, detail = await client.get(detail_path, headers=_forward_headers(request))
        if detail_status != 200:
            return _auth_failure(
                detail_status,
                detail,
                request,
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )

        from_version = from_
        if from_version is None:
            list_status, listing = await client.get(
                ADMIN_KB_RELEASES_PATH,
                headers=_forward_headers(request),
                params={"limit": "100"},
            )
            if list_status == 200:
                versions = [
                    _text(_as_mapping(item).get("version"))
                    for item in _items(_as_mapping(listing), "releases")
                ]
                if version in versions:
                    index = versions.index(version)
                    if index + 1 < len(versions):
                        from_version = versions[index + 1]

        diff_payload: object = {"changes": []}
        if from_version is not None:
            diff_status, diff_payload = await client.get(
                ADMIN_KB_RELEASE_DIFF_PATH.format(version=_quote_segment(version)),
                headers=_forward_headers(request),
                params={"from": from_version},
            )
            if diff_status != 200:
                diff_payload = {"changes": []}
        return HTMLResponse(
            _render_release_detail(
                detail,
                diff_payload=diff_payload,
                from_version=from_version,
                role=role,
            )
        )

    @router.get(PAGE_KB_DOCUMENTS_PATH, response_class=HTMLResponse)
    async def documents_page(
        request: Request,
        version: str | None = None,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status, payload, request, back_href=PAGE_KB_RELEASES_PATH, back_label="返回版本列表"
            )
        page_size = _requested_page_size(limit)
        request_params = {
            **({"version": version} if version is not None else {}),
            "limit": str(page_size),
        }
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_KB_DOCUMENTS_PATH,
            headers=_forward_headers(request),
            params=request_params,
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        return HTMLResponse(
            _render_documents(
                data,
                role=role,
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.get(PAGE_KB_DOCUMENT_DETAIL_PATH, response_class=HTMLResponse)
    async def document_page(path: str, request: Request, version: str | None = None) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status, payload, request, back_href=PAGE_KB_RELEASES_PATH, back_label="返回版本列表"
            )
        data_status, data = await client.get(
            _api_document_path(path),
            headers=_forward_headers(request),
            params={"version": version} if version else None,
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_DOCUMENTS_PATH,
                back_label="返回文件列表",
            )
        return HTMLResponse(_render_document(data, role=role))

    @router.get(PAGE_KB_SEARCH_PATH, response_class=HTMLResponse)
    async def search_page(
        request: Request,
        q: str = "",
        scope: str = "release",
        version: str | None = None,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status, payload, request, back_href=PAGE_KB_SEARCH_PATH, back_label="返回搜索"
            )
        if not q:
            return HTMLResponse(
                _render_search(
                    {"hits": [], "total": 0, "limit": _requested_page_size(limit)},
                    role=role,
                    query=q,
                    scope=scope,
                    version=version or "",
                    page=1,
                )
            )
        page_size = _requested_page_size(limit)
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_KB_SEARCH_PATH,
            headers=_forward_headers(request),
            params={
                "q": q,
                "scope": scope,
                "limit": str(page_size),
                **({"version": version} if version else {}),
            },
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            return _auth_failure(
                data_status, data, request, back_href=PAGE_KB_SEARCH_PATH, back_label="返回搜索"
            )
        resolved_version = _text(_as_mapping(data).get("version")) or (version or "")
        return HTMLResponse(
            _render_search(
                data,
                role=role,
                query=q,
                scope=scope,
                version=resolved_version,
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.post(PAGE_KB_PUBLISH_ACTION_PATH)
    async def publish_action(request: Request) -> Response:
        form = await _form(request)
        return RedirectResponse(
            f"{PAGE_KB_PUBLISH_CONFIRM_PATH}?summary={quote(form.get('summary', ''), safe='')}",
            status_code=303,
        )

    @router.get(PAGE_KB_PUBLISH_CONFIRM_PATH, response_class=HTMLResponse)
    async def publish_confirm_page(request: Request, summary: str = "") -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status, payload, request, back_href=PAGE_DRAFT_PATH, back_label="返回待发布页"
            )
        if role != _ROLE_ADMIN:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "只有管理员可以发布草稿"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回待发布页",
            )
        data_status, data = await client.get(ADMIN_KB_DRAFT_PATH, headers=_forward_headers(request))
        if data_status != 200:
            return _auth_failure(
                data_status, data, request, back_href=PAGE_DRAFT_PATH, back_label="返回待发布页"
            )
        return HTMLResponse(
            _render_publish_confirm(data, summary=summary, csrf=_csrf_token(request), role=role)
        )

    @router.post(PAGE_KB_PUBLISH_CONFIRM_PATH)
    async def publish_confirm_action(request: Request) -> Response:
        form = await _form(request)
        revision = _required_revision(form)
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status, payload, request, back_href=PAGE_DRAFT_PATH, back_label="返回待发布页"
            )
        if role != _ROLE_ADMIN:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "只有管理员可以发布草稿"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回待发布页",
            )
        if revision is None:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "expected_revision 必须是 ≥1 的整数"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回待发布页",
            )
        summary = form.get("summary", "")
        api_status, api_payload = await client.request(
            "POST",
            ADMIN_KB_RELEASES_PATH,
            headers=_forward_headers(request),
            json_body={"summary": summary, "expected_revision": revision},
        )
        if 200 <= api_status < 300:
            version = _text(_as_mapping(api_payload).get("version"))
            return RedirectResponse(
                PAGE_KB_RELEASE_DETAIL_PATH.replace("{version}", _quote_segment(version)),
                status_code=302,
            )
        draft_status, draft = await client.get(
            ADMIN_KB_DRAFT_PATH, headers=_forward_headers(request)
        )
        if (
            api_status == 409
            and _text(_as_mapping(_as_mapping(api_payload).get("error")).get("code"))
            == "E_KB_REVISION_CONFLICT"
        ):
            error = _as_mapping(_as_mapping(api_payload).get("error"))
            details = _as_mapping(error.get("details"))
            conflict_message = (
                f"{_text(error.get('message'))}。确认页 revision "
                f"{_text(details.get('expected_revision'))}，当前 revision "
                f"{_text(details.get('actual_revision'))}。"
            )
            if draft_status == 200:
                return HTMLResponse(
                    _render_publish_confirm(
                        draft,
                        summary=summary,
                        csrf=_csrf_token(request),
                        role=role,
                        error=conflict_message,
                    ),
                    status_code=409,
                )
        if draft_status == 200:
            error_message = _text(
                _as_mapping(_as_mapping(api_payload).get("error")).get("message")
            )
            return HTMLResponse(
                _render_publish_confirm(
                    draft,
                    summary=summary,
                    csrf=_csrf_token(request),
                    role=role,
                    error=error_message,
                ),
                status_code=api_status,
            )
        return _error_page(
            api_status, api_payload, back_href=PAGE_DRAFT_PATH, back_label="返回待发布页"
        )

    # ------------------------------------------------------------ 审核页面

    @router.get(PAGE_KB_SUBMISSIONS_PATH, response_class=HTMLResponse)
    async def submissions_page(
        request: Request,
        status: str = "pending",
        staged: bool | None = None,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_KB_SUBMISSIONS_PATH,
                back_label="返回提交列表",
            )
        page_size = _requested_page_size(limit)
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_KB_SUBMISSIONS_PATH,
            headers=_forward_headers(request),
            params={
                "limit": str(page_size),
                "status": status,
                **({"staged": str(staged).lower()} if staged is not None else {}),
            },
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_SUBMISSIONS_PATH,
                back_label="返回提交列表",
            )
        return HTMLResponse(
            _render_submissions(
                data,
                role=role,
                csrf=_csrf_token(request),
                status_filter=status,
                staged_filter=staged,
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.get(PAGE_KB_SUBMISSION_DETAIL_PATH, response_class=HTMLResponse)
    async def submission_detail(submission_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_KB_SUBMISSIONS_PATH,
                back_label="返回提交列表",
            )
        data_status, data = await client.get(
            ADMIN_KB_SUBMISSION_DETAIL_PATH.format(id=_quote_segment(submission_id)),
            headers=_forward_headers(request),
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_SUBMISSIONS_PATH,
                back_label="返回提交列表",
            )
        return HTMLResponse(_render_submission_detail(data, role=role, csrf=_csrf_token(request)))

    @router.post(PAGE_KB_REVIEW_ACTION_PATH)
    async def review_action(submission_id: str, request: Request) -> Response:
        form = await _form(request)
        body: dict[str, object] = {"status": form.get("status", "")}
        if "comment" in form:
            body["comment"] = form["comment"]
        if "stage" in form:
            body["stage"] = form["stage"].strip().lower() in ("1", "true", "on", "yes")
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, payload = await client.request(
            "POST",
            ADMIN_KB_SUBMISSION_REVIEW_PATH.format(id=_quote_segment(submission_id)),
            headers=_forward_headers(request),
            json_body=body,
        )
        detail_href = f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}"
        if not 200 <= status < 300:
            return _error_page(
                status,
                payload,
                back_href=PAGE_KB_SUBMISSIONS_PATH,
                back_label="返回提交列表",
            )
        result = _as_mapping(payload)
        if result.get("staged") is False:
            error = _as_mapping(result.get("stage_error"))
            message = _text(error.get("message")) or "已接受，但未加入待发布"
            hint = _text(error.get("hint"))
            role, _, _ = await _current_role(client, request)
            warning = (
                '<p class="warn">提交已接受，但没有加入待发布草稿。</p>'
                f"<p>{_e(message)}</p>"
                + (f"<p>{_e(hint)}</p>" if hint else "")
                + f"<p>{_link(detail_href, '返回提交详情，稍后重试加入待发布')}</p>"
            )
            return HTMLResponse(_page("审核结果", warning, role=role))
        return RedirectResponse(detail_href, status_code=303)

    @router.post(PAGE_KB_BATCH_ACTION_PATH)
    async def batch_action(request: Request) -> Response:
        values = await _form_values(request)
        submission_ids = values.get("submission_id", [])
        status_filter = _text(values.get("status", ["pending"])[0]) or "pending"
        staged_filter = _text(values.get("staged", [""])[0])
        limit_value = _text(values.get("limit", [""])[0])
        page = _positive_int(_text(values.get("page", ["1"])[0]), fallback=1) or 1
        cursor = _text(values.get("cursor", [""])[0]) or None
        prev_cursors = values.get("prev_cursor", [])
        return_href = _page_query(
            path=PAGE_KB_SUBMISSIONS_PATH,
            params={
                "status": status_filter,
                "staged": staged_filter,
                **({"limit": limit_value} if limit_value else {}),
            },
            page=page,
            cursor=cursor,
            prev_cursors=prev_cursors,
        )
        client = AdminPageClient(cast(ASGIApp, request.app))
        headers = _forward_headers(request)
        if not submission_ids:
            role, _, _ = await _current_role(client, request)
            empty_parts = (
                '<h2>批量结果</h2>'
                '<p class="warn">未选择任何提交，未执行审核。</p>'
                f'<p>{_link(return_href, "返回提交列表")} '
                f'{_link(PAGE_DRAFT_PATH, "去待发布页")}</p>'
            )
            return HTMLResponse(_page("批量审核", empty_parts, role=role))
        accepted: list[str] = []
        staged: list[str] = []
        failed: list[tuple[str, str]] = []
        results: list[tuple[str, str, str]] = []
        for submission_id in submission_ids:
            detail_status, detail = await client.get(
                ADMIN_KB_SUBMISSION_DETAIL_PATH.format(id=_quote_segment(submission_id)),
                headers=headers,
            )
            if detail_status != 200:
                reason = "读取提交失败"
                failed.append((submission_id, reason))
                results.append((submission_id, "失败", reason))
                continue
            current = _text(_as_mapping(detail).get("status"))
            already_staged = bool(_text(_as_mapping(detail).get("staged_at")))
            if current == "accepted" and already_staged:
                results.append((submission_id, "跳过", "已在待发布，无需重复操作"))
                continue
            if current == "pending":
                status, payload = await client.request(
                    "POST",
                    ADMIN_KB_SUBMISSION_REVIEW_PATH.format(id=_quote_segment(submission_id)),
                    headers=headers,
                    json_body={"status": "accepted", "stage": True},
                )
            elif current == "accepted":
                status, payload = await client.request(
                    "POST",
                    ADMIN_KB_SUBMISSION_APPLY_PATH.format(id=_quote_segment(submission_id)),
                    headers=headers,
                    json_body={},
                )
            else:
                reason = f"状态 {current} 不能加入待发布"
                failed.append((submission_id, reason))
                results.append((submission_id, "失败", reason))
                continue
            if 200 <= status < 300:
                result = _as_mapping(payload)
                if result.get("staged") is False:
                    error = _as_mapping(result.get("stage_error"))
                    message = _text(error.get("message")) or "已接受，但未加入待发布"
                    reason = f"已接受但未加入待发布：{message}"
                    failed.append((submission_id, reason))
                    results.append((submission_id, "失败", reason))
                elif current == "pending":
                    accepted.append(submission_id)
                    results.append((submission_id, "已接受并加入待发布", ""))
                else:
                    staged.append(submission_id)
                    results.append((submission_id, "已加入待发布", ""))
            else:
                error = _as_mapping(_as_mapping(payload).get("error"))
                reason = _text(error.get("message")) or f"HTTP {status}"
                failed.append((submission_id, reason))
                results.append((submission_id, "失败", reason))

        parts = ["<h2>批量结果</h2>"]
        if failed and (accepted or staged):
            parts.append('<p class="warn">部分失败：成功项已保留，失败项请按逐条结果处理。</p>')
        parts.append(
            f"<p>接受并加入待发布：{len(accepted)} 个；直接加入待发布：{len(staged)} 个。</p>"
        )
        result_items = "".join(
            f"<li><code>{_e(item)}</code>：{_e(outcome)}"
            f"{f'，{_e(reason)}' if reason else ''}</li>"
            for item, outcome, reason in results
        )
        parts.append(f"<h3>逐条结果</h3><ul>{result_items}</ul>")
        parts.append(
            f"<p>{_link(return_href, '返回提交列表')} "
            f"{_link(PAGE_DRAFT_PATH, '去待发布页')}</p>"
        )
        role, _, _ = await _current_role(client, request)
        return HTMLResponse(_page("批量审核", "".join(parts), role=role))

    @router.post(PAGE_KB_APPLY_ACTION_PATH)
    async def apply_action(submission_id: str, request: Request) -> Response:
        return await _write_action(
            request,
            method="POST",
            api_path=ADMIN_KB_SUBMISSION_APPLY_PATH.format(id=_quote_segment(submission_id)),
            body={},
            success_path=f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}",
            back_href=PAGE_KB_SUBMISSIONS_PATH,
            back_label="返回提交列表",
        )

    # ------------------------------------------------------------ 草稿页面

    @router.get(PAGE_DRAFT_PATH, response_class=HTMLResponse)
    async def draft_page(
        request: Request,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        if role == _ROLE_VIEWER:
            # 注 9：viewer 不可读草稿。页面不请求草稿 API，也不渲染任何草稿内容。
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "viewer 不可读草稿"),
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        page_size = _requested_page_size(limit)
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_KB_DRAFT_PATH,
            headers=_forward_headers(request),
            params={"limit": str(page_size)},
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            if _is_stale_draft_cursor(data):
                first_status, first_page = await client.get(
                    ADMIN_KB_DRAFT_PATH,
                    headers=_forward_headers(request),
                    params={"limit": str(page_size)},
                )
                if first_status == 200:
                    data = first_page
                    actual_cursor = None
                    history = []
                    actual_page = 1
                    notice = "草稿已更新，已返回第 1 页。当前筛选条件已保留。"
                else:
                    return _auth_failure(
                        first_status,
                        first_page,
                        request,
                        back_href=PAGE_DRAFT_PATH,
                        back_label="返回草稿",
                    )
            else:
                return _auth_failure(
                    data_status,
                    data,
                    request,
                    back_href=PAGE_KB_RELEASES_PATH,
                    back_label="返回版本列表",
                )
        staged: list[object] = []
        submissions_status, submissions = await client.get(
            ADMIN_KB_SUBMISSIONS_PATH,
            headers=_forward_headers(request),
            params={"status": "accepted", "staged": "true", "limit": "200"},
        )
        if submissions_status == 200:
            staged = [
                item
                for item in _items(_as_mapping(submissions), "submissions")
                if _text(_as_mapping(item).get("staged_at"))
                and not _text(_as_mapping(item).get("published_version"))
            ]
        return HTMLResponse(
            _render_draft(
                data,
                role=role,
                csrf=_csrf_token(request),
                staged_submissions=staged,
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.get(PAGE_DRAFT_FILE_PATH, response_class=HTMLResponse)
    async def draft_file_page(path: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        if role == _ROLE_VIEWER:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "viewer 不可读草稿"),
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        data_status, data = await client.get(
            _api_file_path(path),
            headers=_forward_headers(request),
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        draft_status, draft = await client.get(
            ADMIN_KB_DRAFT_PATH, headers=_forward_headers(request)
        )
        revision: object = None
        if draft_status == 200:
            revision = _as_mapping(draft).get("revision")
        return HTMLResponse(
            _render_draft_file(data, role=role, revision=revision, csrf=_csrf_token(request))
        )

    @router.get(PAGE_DRAFT_CREATE_PATH, response_class=HTMLResponse)
    async def draft_create_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        if role != _ROLE_ADMIN:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "只有管理员可以新建草稿文件"),
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        data_status, data = await client.get(ADMIN_KB_DRAFT_PATH, headers=_forward_headers(request))
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        revision = _text(_as_mapping(data).get("revision"))
        csrf = _csrf_token(request)
        body = (
            f"<p>{_link(PAGE_DRAFT_PATH, '返回草稿')}</p>"
            "<h2>新建文件</h2>"
            f'<form method="post" action="{PAGE_DRAFT_CREATE_PATH}">'
            f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_e(csrf)}">'
            f'<input type="hidden" name="expected_revision" value="{_e(revision)}">'
            '<p><input name="path" placeholder="docs/example.md" size="60" required></p>'
            '<p><textarea name="content" placeholder="文件内容"></textarea></p>'
            '<p><button type="submit">新建文件</button></p>'
            "</form>"
        )
        return HTMLResponse(_page("新建草稿文件", body, role=role))

    @router.post(PAGE_DRAFT_CREATE_PATH)
    async def draft_create_action(request: Request) -> Response:
        form = await _form(request)
        path = form.get("path", "").strip()
        revision = _required_revision(form)
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        if role == _ROLE_VIEWER:
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "viewer 不可读草稿"),
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        if not path:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "path 必填"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        try:
            path = validate_relative_path(path)
        except CogLinkError as exc:
            return _error_page(
                http_status(exc.code),
                _synthetic_error(str(exc.code), exc.message),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        if revision is None:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "expected_revision 必须是 ≥1 的整数"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        return await _write_action(
            request,
            method="PUT",
            api_path=_api_file_path(path),
            body={"content": form.get("content", ""), "expected_revision": revision},
            success_path=f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}",
            back_href=PAGE_DRAFT_PATH,
            back_label="返回草稿",
            conflict_content=form.get("content", ""),
            conflict_reload_href=f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}",
        )

    # 删除使用独立前缀，避免 `files/{path:path}` 把名为 `delete` 的文件当成删除动作。
    @router.post(PAGE_DRAFT_FILE_DELETE_PATH)
    async def draft_delete_action(path: str, request: Request) -> Response:
        form = await _form(request)
        revision = _required_revision(form)
        if revision is None:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "expected_revision 必须是 ≥1 的整数"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        return await _write_action(
            request,
            method="DELETE",
            api_path=_api_file_path(path),
            body={"expected_revision": revision},
            success_path=PAGE_DRAFT_PATH,
            back_href=PAGE_DRAFT_PATH,
            back_label="返回草稿",
        )

    @router.post(PAGE_DRAFT_FILE_SAVE_PATH)
    async def draft_save_action(path: str, request: Request) -> Response:
        form = await _form(request)
        revision = _required_revision(form)
        if revision is None:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "expected_revision 必须是 ≥1 的整数"),
                back_href=PAGE_DRAFT_PATH,
                back_label="返回草稿",
            )
        return await _write_action(
            request,
            method="PUT",
            api_path=_api_file_path(path),
            body={"content": form.get("content", ""), "expected_revision": revision},
            success_path=f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}",
            back_href=PAGE_DRAFT_PATH,
            back_label="返回草稿",
            conflict_content=form.get("content", ""),
            conflict_reload_href=f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}",
        )

    # ------------------------------------------------------------ 客户端页面

    @router.get(PAGE_CLIENTS_PATH, response_class=HTMLResponse)
    async def clients_page(
        request: Request,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        prev_cursor: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_CLIENTS_PATH,
                back_label="返回客户端列表",
            )
        page_size = _requested_page_size(limit)
        data_status, data, actual_page, actual_cursor, history, notice = await _paged_get(
            client,
            ADMIN_CLIENTS_PATH,
            headers=_forward_headers(request),
            params={"limit": str(page_size)},
            page=page,
            cursor=cursor,
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_CLIENTS_PATH,
                back_label="返回客户端列表",
            )
        return HTMLResponse(
            _render_clients(
                data,
                role=role,
                csrf=_csrf_token(request),
                cursor=actual_cursor,
                prev_cursors=history or prev_cursor or [],
                page=actual_page,
                notice=notice,
            )
        )

    @router.post(PAGE_CLIENTS_PATH)
    async def clients_create(request: Request) -> Response:
        form = await _form(request)
        name = form.get("name", "").strip()
        ttl_raw = form.get("ttl_hours", "24")
        try:
            ttl = int(ttl_raw)
        except ValueError:
            ttl = 0
        if not name or not 1 <= ttl <= 168:
            return _error_page(
                400,
                _synthetic_error("E_INVALID_PARAMS", "name 必填，ttl_hours 必须在 1..168 之间"),
                back_href=PAGE_CLIENTS_PATH,
                back_label="返回客户端列表",
            )
        client = AdminPageClient(cast(ASGIApp, request.app))
        status, payload = await client.request(
            "POST",
            ADMIN_CLIENTS_PATH,
            headers=_forward_headers(request),
            json_body={"name": name, "ttl_hours": ttl},
        )
        if not 200 <= status < 300:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_CLIENTS_PATH,
                back_label="返回客户端列表",
            )
        code = _text(_as_mapping(payload).get("code"))
        list_status, listing = await client.get(
            ADMIN_CLIENTS_PATH,
            headers=_forward_headers(request),
            params={"limit": "50"},
        )
        role, _, _ = await _current_role(client, request)
        if list_status != 200:
            listing = {"clients": []}
        return HTMLResponse(
            _render_clients(
                listing,
                role=role or _ROLE_ADMIN,
                csrf=_csrf_token(request),
                code=code,
                created_name=name,
            ),
            headers={"Cache-Control": "no-store"},
        )

    @router.get(PAGE_CLIENT_DETAIL_PATH, response_class=HTMLResponse)
    async def client_detail(node_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                status,
                payload,
                request,
                back_href=PAGE_CLIENTS_PATH,
                back_label="返回客户端列表",
            )
        data_status, data = await client.get(
            ADMIN_CLIENT_DETAIL_PATH.format(node_id=_quote_segment(node_id)),
            headers=_forward_headers(request),
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_CLIENTS_PATH,
                back_label="返回客户端列表",
            )
        return HTMLResponse(_render_client_detail(data, role=role, csrf=_csrf_token(request)))

    @router.post(PAGE_CLIENT_UPDATE_ACTION_PATH)
    async def client_update(node_id: str, request: Request) -> Response:
        form = await _form(request)
        body: dict[str, object] = {}
        if "name" in form:
            body["name"] = form["name"]
        if "enabled" in form:
            body["enabled"] = form["enabled"].strip().lower() in ("1", "true", "on", "yes")
        return await _write_action(
            request,
            method="PUT",
            api_path=ADMIN_CLIENT_DETAIL_PATH.format(node_id=_quote_segment(node_id)),
            body=body,
            success_path=f"{PAGE_CLIENTS_PATH}/{_quote_segment(node_id)}",
            back_href=PAGE_CLIENTS_PATH,
            back_label="返回客户端列表",
        )

    @router.post(PAGE_CLIENT_DELETE_ACTION_PATH)
    async def client_delete(node_id: str, request: Request) -> Response:
        return await _write_action(
            request,
            method="DELETE",
            api_path=ADMIN_CLIENT_DETAIL_PATH.format(node_id=_quote_segment(node_id)),
            body={},
            success_path=PAGE_CLIENTS_PATH,
            back_href=PAGE_CLIENTS_PATH,
            back_label="返回客户端列表",
        )

    # ---------------------------------------------------------- 分发状态页面

    @router.get(PAGE_KB_NODES_PATH, response_class=HTMLResponse)
    async def nodes_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_KB_NODES_PATH,
                back_label="返回分发状态",
            )
        data_status, data = await client.get(ADMIN_KB_NODES_PATH, headers=_forward_headers(request))
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_NODES_PATH,
                back_label="返回分发状态",
            )
        return HTMLResponse(_render_nodes(data, role=role))

    @router.get(PAGE_KB_NODE_DETAIL_PATH, response_class=HTMLResponse)
    async def node_detail(node_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _auth_failure(
                me_status,
                me_payload,
                request,
                back_href=PAGE_KB_NODES_PATH,
                back_label="返回分发状态",
            )
        data_status, data = await client.get(
            ADMIN_KB_NODE_DETAIL_PATH.format(node_id=_quote_segment(node_id)),
            headers=_forward_headers(request),
        )
        if data_status != 200:
            return _auth_failure(
                data_status,
                data,
                request,
                back_href=PAGE_KB_NODES_PATH,
                back_label="返回分发状态",
            )
        return HTMLResponse(_render_node_detail(data, role=role))

    return router
