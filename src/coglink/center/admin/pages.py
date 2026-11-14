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
from collections.abc import Mapping
from typing import cast
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp

from coglink.common.log import get_logger
from coglink.protocol.routes import (
    ADMIN_KB_DRAFT_FILE_PATH,
    ADMIN_KB_DRAFT_PATH,
    ADMIN_KB_NODE_DETAIL_PATH,
    ADMIN_KB_NODES_PATH,
    ADMIN_KB_RELEASE_DETAIL_PATH,
    ADMIN_KB_RELEASE_DIFF_PATH,
    ADMIN_KB_RELEASES_PATH,
    ADMIN_KB_SUBMISSION_DETAIL_PATH,
    ADMIN_KB_SUBMISSION_REVIEW_PATH,
    ADMIN_KB_SUBMISSIONS_PATH,
    ADMIN_ME_PATH,
    ADMIN_TASK_DETAIL_PATH,
    ADMIN_TASKS_PATH,
)

logger = get_logger(__name__)

__all__ = [
    "PAGE_DRAFT_FILE_PATH",
    "PAGE_DRAFT_PATH",
    "PAGE_KB_NODES_PATH",
    "PAGE_KB_NODE_DETAIL_PATH",
    "PAGE_KB_RELEASES_PATH",
    "PAGE_KB_RELEASE_DETAIL_PATH",
    "PAGE_KB_SUBMISSIONS_PATH",
    "PAGE_KB_SUBMISSION_DETAIL_PATH",
    "PAGE_TASK_DETAIL_PATH",
    "PAGE_TASKS_PATH",
    "build_pages_router",
]

#: 页面路由（不登记在 `protocol.routes`；注 2）。
PAGE_HOME_PATH = "/admin"
PAGE_TASKS_PATH = "/admin/tasks"
PAGE_TASK_DETAIL_PATH = "/admin/tasks/{task_id}"

PAGE_KB_RELEASES_PATH = "/admin/kb/releases"
PAGE_KB_RELEASE_DETAIL_PATH = "/admin/kb/releases/{version}"
PAGE_KB_SUBMISSIONS_PATH = "/admin/kb/submissions"
PAGE_KB_SUBMISSION_DETAIL_PATH = "/admin/kb/submissions/{submission_id}"
PAGE_DRAFT_PATH = "/admin/kb/draft"
PAGE_DRAFT_FILE_PATH = "/admin/kb/draft/files/{path:path}"
PAGE_KB_NODES_PATH = "/admin/kb/nodes"
PAGE_KB_NODE_DETAIL_PATH = "/admin/kb/nodes/{node_id}"

#: 页面上的写操作入口。它们是**页面路由**，不是 API；数据仍转交 `/api/v1/admin/*`。
PAGE_KB_REVIEW_ACTION_PATH = "/admin/kb/submissions/{submission_id}/review"
PAGE_DRAFT_FILE_SAVE_PATH = "/admin/kb/draft/files/{path:path}"
PAGE_DRAFT_FILE_DELETE_PATH = "/admin/kb/draft/files/{path:path}/delete"
PAGE_KB_PUBLISH_ACTION_PATH = "/admin/kb/releases"

#: 转发给 Admin API 的凭据头。Host 不转发：进程内请求有自己的 base_url。
_FORWARDED_HEADERS = ("authorization", "cookie", "x-request-id", "x-csrf-token")

#: 未知结果的两种状态：`timeout_unknown` 与「已下发但没开始」的 `timeout_not_started`。
_UNKNOWN_STATUSES = frozenset({"timeout_unknown", "timeout_not_started"})

_ROLE_ADMIN = "admin"
_ROLE_OPERATOR = "operator"
_ROLE_VIEWER = "viewer"

_STYLE = (
    "body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;margin:2rem;color:#1f2328}"
    "nav{margin-bottom:1rem;padding:.5rem 0;border-bottom:1px solid #d0d7de}"
    "nav a{margin-right:1rem}"
    "table{border-collapse:collapse;width:100%;margin-top:1rem}"
    "th,td{border:1px solid #d0d7de;padding:.4rem .6rem;text-align:left;vertical-align:top}"
    "th{background:#f6f8fa}"
    ".warn{background:#fff8c5;border:1px solid #d4a72c;padding:.75rem 1rem;border-radius:6px}"
    ".muted{color:#57606a}"
    ".danger{background:#ffebe9;border:1px solid #cf222e;padding:.5rem .75rem;border-radius:6px}"
    "code,pre{background:#f6f8fa;padding:.1rem .3rem;border-radius:4px}"
    "pre{overflow:auto;padding:.75rem}"
    "textarea{width:100%;min-height:14rem;font-family:ui-monospace,monospace}"
    "form.inline{display:inline-block;margin-right:.5rem}"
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


def _link(href: str, label: object) -> str:
    return f'<a href="{_e(href)}">{_e(label)}</a>'


def _page(title: str, body: str, *, role: str | None = None) -> str:
    navigation = ""
    if role is not None:
        links = [
            ("任务", PAGE_TASKS_PATH),
            ("知识库版本", PAGE_KB_RELEASES_PATH),
            ("提交审核", PAGE_KB_SUBMISSIONS_PATH),
        ]
        if role != _ROLE_VIEWER:
            links.append(("草稿", PAGE_DRAFT_PATH))
        links.append(("分发状态", PAGE_KB_NODES_PATH))
        navigation = (
            "<nav>"
            + "".join(_link(href, label) for label, href in links)
            + f'<span class="muted">角色：{_e(role)}</span></nav>'
        )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>"
        f"<body>{navigation}<main><h1>{_e(title)}</h1>{body}</main></body></html>"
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
        rows.append('<tr><td colspan="7" class="muted">暂无任务</td></tr>')
    body = (
        '<p><a href="/admin/tasks">刷新列表</a></p>'
        "<table><thead><tr><th>task_id</th><th>action</th><th>device_id</th>"
        "<th>status</th><th>error_code</th><th>created_at</th><th>duration_ms</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _page("任务列表", body, role=None)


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
    return _page("任务详情", body, role=None)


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
    message = _text(error.get("message"))
    body = (
        f"<p>{_link(back_href, back_label)}</p>"
        f"<p><code>{_e(code)}</code></p>"
        f'<p class="muted">{_e(message)}</p>'
    )
    return HTMLResponse(_page("请求失败", body), status_code=status)


def _synthetic_error(code: str, message: str) -> dict[str, object]:
    return {"error": {"code": code, "message": message}}


def _forward_headers(request: Request, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in _FORWARDED_HEADERS:
        value = request.headers.get(name)
        if value is not None:
            headers[name] = value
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
        transport = httpx.ASGITransport(app=self._app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://center.internal"
        ) as client:
            response = await client.request(
                method,
                path,
                headers=dict(headers),
                params=params,
                json=None if json_body is None else dict(json_body),
            )
        # ADMIN-010 的请求日志证据：页面拿到的每一份数据都对应一条 `/api/v1/admin/*`。
        logger.info("管理页面取数", path=path, status=response.status_code)
        try:
            payload: object = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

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


def _quote_segment(value: str) -> str:
    return quote(value, safe="")


# ------------------------------------------------------------------ 知识库页面


def _render_releases(payload: object, *, role: str) -> str:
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
            f'<form method="post" action="{PAGE_KB_PUBLISH_ACTION_PATH}">'
            '<p><input name="summary" placeholder="版本说明" size="60"></p>'
            '<p><button type="submit">发布草稿</button></p>'
            "</form>"
        )
    body = (
        '<p><a href="/admin/kb/releases">刷新列表</a></p>'
        "<table><thead><tr><th>version</th><th>base_version</th><th>summary</th>"
        "<th>file_count</th><th>size</th><th>created_by</th><th>created_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        f"{publish}"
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
        files.append(
            "<tr>"
            f"<td>{_e(path)}</td>"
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


def _render_submissions(payload: object, *, role: str) -> str:
    data = _as_mapping(payload)
    rows: list[str] = []
    for item in _items(data, "submissions"):
        submission = _as_mapping(item)
        submission_id = _text(submission.get("submission_id"))
        link = _link(
            f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}",
            submission_id,
        )
        rows.append(
            "<tr>"
            f"<td>{link}</td>"
            f"<td>{_e(submission.get('node_id'))}</td>"
            f"<td>{_e(submission.get('base_version'))}</td>"
            f"<td>{_e(submission.get('status'))}</td>"
            f"<td>{_e(submission.get('file_count'))}</td>"
            f"<td>{_e(submission.get('summary'))}</td>"
            f"<td>{_e(submission.get('created_at'))}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="7" class="muted">暂无提交</td></tr>')

    body = (
        "<p>"
        f"{_link(f'{PAGE_KB_SUBMISSIONS_PATH}?status=pending', '待审核')} "
        f"{_link(f'{PAGE_KB_SUBMISSIONS_PATH}?status=accepted', '已接受')} "
        f"{_link(f'{PAGE_KB_SUBMISSIONS_PATH}?status=rejected', '已拒绝')} "
        f"{_link(PAGE_KB_SUBMISSIONS_PATH, '全部')}"
        "</p>"
        "<table><thead><tr><th>submission_id</th><th>node_id</th><th>base_version</th>"
        "<th>status</th><th>file_count</th><th>summary</th><th>created_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _page("提交审核", body, role=role)


def _render_submission_detail(payload: object, *, role: str) -> str:
    submission = _as_mapping(payload)
    submission_id = _text(submission.get("submission_id"))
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
    if role in (_ROLE_ADMIN, _ROLE_OPERATOR) and status == "pending":
        action = f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}/review"
        actions = (
            "<h2>审核</h2>"
            f'<form class="inline" method="post" action="{_e(action)}">'
            '<input type="hidden" name="status" value="accepted">'
            '<button type="submit">接受提交</button>'
            "</form>"
            f'<form class="inline" method="post" action="{_e(action)}">'
            '<input type="hidden" name="status" value="rejected">'
            '<button type="submit">拒绝提交</button>'
            "</form>"
            f'<form method="post" action="{_e(action)}">'
            '<p><input name="comment" placeholder="审核意见" size="60"></p>'
            '<input type="hidden" name="status" value="accepted">'
            '<button type="submit">接受提交</button>'
            "</form>"
        )

    body = (
        f"<p>{_link(PAGE_KB_SUBMISSIONS_PATH, '返回提交列表')}</p>"
        f"{overview}"
        "<h2>文件变化</h2>"
        "<table><thead><tr><th>path</th><th>action</th><th>bytes</th><th>md5</th>"
        f"</tr></thead><tbody>{''.join(files)}</tbody></table>"
        f"{actions}"
    )
    return _page("提交详情", body, role=role)


def _render_draft(payload: object, *, role: str) -> str:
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

    body = (
        '<p><a href="/admin/kb/draft">刷新草稿</a></p>'
        f"{overview}"
        "<table><thead><tr><th>path</th><th>action</th><th>size</th><th>updated_at</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _page("草稿", body, role=role)


def _render_draft_file(payload: object, *, role: str, revision: object) -> str:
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
    if role == _ROLE_ADMIN:
        save_action = f"{PAGE_DRAFT_PATH}/files/{_quote_path(path)}"
        delete_action = f"{save_action}/delete"
        actions = (
            "<h2>编辑</h2>"
            f'<form method="post" action="{_e(save_action)}">'
            f'<textarea name="content">{_e(content)}</textarea>'
            f'<input type="hidden" name="expected_revision" value="{_e(revision)}">'
            '<p><button type="submit">保存文件</button></p>'
            "</form>"
            "<h2>删除</h2>"
            f'<form method="post" action="{_e(delete_action)}">'
            f'<input type="hidden" name="expected_revision" value="{_e(revision)}">'
            '<button type="submit">删除文件</button>'
            "</form>"
        )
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
) -> Response:
    client = AdminPageClient(cast(ASGIApp, request.app))
    status, payload = await client.request(
        method, api_path, headers=_forward_headers(request), json_body=body
    )
    if 200 <= status < 300:
        return RedirectResponse(success_path, status_code=303)
    return _error_page(status, payload, back_href=back_href, back_label=back_label)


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
            ADMIN_TASK_DETAIL_PATH.format(task_id=quote(task_id, safe="")),
            headers=_forward_headers(request),
        )
        if status != 200:
            return _error_page(status, payload)
        return HTMLResponse(_render_task_detail(payload))

    # ------------------------------------------------------------ 版本页面

    @router.get(PAGE_KB_RELEASES_PATH, response_class=HTMLResponse)
    async def releases_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                status, payload, back_href=PAGE_KB_RELEASES_PATH, back_label="返回版本列表"
            )
        data_status, data = await client.get(
            ADMIN_KB_RELEASES_PATH,
            headers=_forward_headers(request),
            params={"limit": "100"},
        )
        if data_status != 200:
            return _error_page(
                data_status, data, back_href=PAGE_KB_RELEASES_PATH, back_label="返回版本列表"
            )
        return HTMLResponse(_render_releases(data, role=role))

    @router.get(PAGE_KB_RELEASE_DETAIL_PATH, response_class=HTMLResponse)
    async def release_detail(
        version: str, request: Request, from_: str | None = Query(None, alias="from")
    ) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, status, payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                status, payload, back_href=PAGE_KB_RELEASES_PATH, back_label="返回版本列表"
            )

        detail_path = ADMIN_KB_RELEASE_DETAIL_PATH.format(version=_quote_segment(version))
        detail_status, detail = await client.get(detail_path, headers=_forward_headers(request))
        if detail_status != 200:
            return _error_page(
                detail_status,
                detail,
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

    @router.post(PAGE_KB_PUBLISH_ACTION_PATH)
    async def publish_action(request: Request) -> Response:
        form = await _form(request)
        return await _write_action(
            request,
            method="POST",
            api_path=ADMIN_KB_RELEASES_PATH,
            body={"summary": form.get("summary", "")},
            success_path=PAGE_KB_RELEASES_PATH,
            back_href=PAGE_KB_RELEASES_PATH,
            back_label="返回版本列表",
        )

    # ------------------------------------------------------------ 审核页面

    @router.get(PAGE_KB_SUBMISSIONS_PATH, response_class=HTMLResponse)
    async def submissions_page(request: Request, status: str = "pending") -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                me_status, me_payload, back_href=PAGE_KB_SUBMISSIONS_PATH, back_label="返回提交列表"
            )
        data_status, data = await client.get(
            ADMIN_KB_SUBMISSIONS_PATH,
            headers=_forward_headers(request),
            params={"status": status, "limit": "100"},
        )
        if data_status != 200:
            return _error_page(
                data_status, data, back_href=PAGE_KB_SUBMISSIONS_PATH, back_label="返回提交列表"
            )
        return HTMLResponse(_render_submissions(data, role=role))

    @router.get(PAGE_KB_SUBMISSION_DETAIL_PATH, response_class=HTMLResponse)
    async def submission_detail(submission_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                me_status, me_payload, back_href=PAGE_KB_SUBMISSIONS_PATH, back_label="返回提交列表"
            )
        data_status, data = await client.get(
            ADMIN_KB_SUBMISSION_DETAIL_PATH.format(id=_quote_segment(submission_id)),
            headers=_forward_headers(request),
        )
        if data_status != 200:
            return _error_page(
                data_status, data, back_href=PAGE_KB_SUBMISSIONS_PATH, back_label="返回提交列表"
            )
        return HTMLResponse(_render_submission_detail(data, role=role))

    @router.post(PAGE_KB_REVIEW_ACTION_PATH)
    async def review_action(submission_id: str, request: Request) -> Response:
        form = await _form(request)
        body: dict[str, object] = {"status": form.get("status", "")}
        if "comment" in form:
            body["comment"] = form["comment"]
        return await _write_action(
            request,
            method="POST",
            api_path=ADMIN_KB_SUBMISSION_REVIEW_PATH.format(id=_quote_segment(submission_id)),
            body=body,
            success_path=f"{PAGE_KB_SUBMISSIONS_PATH}/{_quote_segment(submission_id)}",
            back_href=PAGE_KB_SUBMISSIONS_PATH,
            back_label="返回提交列表",
        )

    # ------------------------------------------------------------ 草稿页面

    @router.get(PAGE_DRAFT_PATH, response_class=HTMLResponse)
    async def draft_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                me_status, me_payload, back_href=PAGE_DRAFT_PATH, back_label="返回草稿"
            )
        if role == _ROLE_VIEWER:
            # 注 9：viewer 不可读草稿。页面不请求草稿 API，也不渲染任何草稿内容。
            return _error_page(
                403,
                _synthetic_error("E_AUTH_FORBIDDEN", "viewer 不可读草稿"),
                back_href=PAGE_KB_RELEASES_PATH,
                back_label="返回版本列表",
            )
        data_status, data = await client.get(ADMIN_KB_DRAFT_PATH, headers=_forward_headers(request))
        if data_status != 200:
            return _error_page(
                data_status, data, back_href=PAGE_KB_RELEASES_PATH, back_label="返回版本列表"
            )
        return HTMLResponse(_render_draft(data, role=role))

    @router.get(PAGE_DRAFT_FILE_PATH, response_class=HTMLResponse)
    async def draft_file_page(path: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                me_status, me_payload, back_href=PAGE_DRAFT_PATH, back_label="返回草稿"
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
            return _error_page(data_status, data, back_href=PAGE_DRAFT_PATH, back_label="返回草稿")
        draft_status, draft = await client.get(
            ADMIN_KB_DRAFT_PATH, headers=_forward_headers(request)
        )
        revision: object = None
        if draft_status == 200:
            revision = _as_mapping(draft).get("revision")
        return HTMLResponse(_render_draft_file(data, role=role, revision=revision))

    # 先注册 `/delete`：路径里的 `{path:path}` 会吞掉后续段，顺序反了会把删除当成保存。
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
        )

    # ---------------------------------------------------------- 分发状态页面

    @router.get(PAGE_KB_NODES_PATH, response_class=HTMLResponse)
    async def nodes_page(request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                me_status, me_payload, back_href=PAGE_KB_NODES_PATH, back_label="返回分发状态"
            )
        data_status, data = await client.get(ADMIN_KB_NODES_PATH, headers=_forward_headers(request))
        if data_status != 200:
            return _error_page(
                data_status, data, back_href=PAGE_KB_NODES_PATH, back_label="返回分发状态"
            )
        return HTMLResponse(_render_nodes(data, role=role))

    @router.get(PAGE_KB_NODE_DETAIL_PATH, response_class=HTMLResponse)
    async def node_detail(node_id: str, request: Request) -> Response:
        client = AdminPageClient(cast(ASGIApp, request.app))
        role, me_status, me_payload = await _current_role(client, request)
        if role is None:
            return _error_page(
                me_status, me_payload, back_href=PAGE_KB_NODES_PATH, back_label="返回分发状态"
            )
        data_status, data = await client.get(
            ADMIN_KB_NODE_DETAIL_PATH.format(node_id=_quote_segment(node_id)),
            headers=_forward_headers(request),
        )
        if data_status != 200:
            return _error_page(
                data_status, data, back_href=PAGE_KB_NODES_PATH, back_label="返回分发状态"
            )
        return HTMLResponse(_render_node_detail(data, role=role))

    return router
