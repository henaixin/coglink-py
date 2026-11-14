"""P4-03：任务列表页与详情页的契约（`specs/R4-P4.md` ADMIN-007/010、SEC-008）。

页面只有两个入口：`GET /admin/tasks` 与 `GET /admin/tasks/{task_id}`。
本文件守住三条页面铁律：

1. **ADMIN-007**：`timeout_unknown` 详情显示「可能已执行」，页面没有「重试」字样，
   也不存在重试接口；
2. **ADMIN-010**：页面模块不写 SQL、不 import 数据库层；数据请求只打
   `/api/v1/admin/*`（用请求日志证明）；
3. **SEC-008**：任务字段里的脚本标签必须被 `html.escape` 成实体，不能原样执行。

页面路径不进 `protocol.routes`（`specs/R4-P4.md` 注 2），因此这里的常量只属于测试。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.time import utc_now_rfc3339

PAGE_TASKS = "/admin/tasks"
PAGE_TASK_DETAIL = "/admin/tasks/{task_id}"

#: 页面模块的物理路径：grep 证据的扫描对象。
PAGES_MODULE = (
    Path(__file__).resolve().parents[2] / "src" / "coglink" / "center" / "admin" / "pages.py"
)

_INSERT_TASK = """
INSERT INTO task (
  task_id, request_id, client_id, device_id, conn_id, action,
  params_redacted_json, params_md5, status, outcome, error_code, error_json,
  exit_code, duration_ms, cancel_requested_at, created_at, dispatched_at,
  started_at, last_progress_at, expires_at, finished_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


@pytest.fixture
def write_forward(forward_db: Path) -> Callable[..., int]:
    def write(sql: str, params: tuple[object, ...] = ()) -> int:
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            return conn.execute(sql, params).rowcount
        finally:
            conn.close()

    return write


def _insert_task(
    write: Callable[..., int],
    *,
    task_id: str,
    status: str = "succeeded",
    outcome: str | None = "succeeded",
    error_code: str | None = None,
    action: str = "tcp_probe",
    device_id: str = "dev-1",
) -> None:
    now = utc_now_rfc3339()
    write(
        _INSERT_TASK,
        (
            task_id,
            f"req-{task_id}",
            "client-lab",
            device_id,
            "conn-0001",
            action,
            '{"host":"10.0.0.1","port":443}',
            "0" * 32,
            status,
            outcome,
            error_code,
            None,
            None,
            None,
            None,
            now,
            now,
            now,
            now,
            now,
            now if status not in ("pending", "dispatched", "running") else None,
        ),
    )


# --------------------------------------------------------------- ADMIN-007


def _mounted_routes(app: object) -> list[object]:
    """本版 FastAPI 的 `include_router` 是惰性的：展开 `_IncludedRouter` 才能看到真实路由。"""
    flattened: list[object] = []
    for route in getattr(app, "routes", []):
        original = getattr(route, "original_router", None)
        if original is None:
            flattened.append(route)
        else:
            flattened.extend(getattr(original, "routes", []))
    return flattened


def test_admin_007_unknown_task_is_marked_without_retry(
    center: TestClient,
    admin_headers: dict[str, str],
    write_forward: Callable[..., int],
) -> None:
    """未知结果只提示「可能已执行」；页面无重试按钮，接口层也没有重试路由。"""
    _insert_task(
        write_forward,
        task_id="t-unknown",
        status="timeout_unknown",
        outcome="unknown",
        error_code="E_TASK_UNKNOWN",
    )

    detail = center.get(PAGE_TASK_DETAIL.format(task_id="t-unknown"), headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert "可能已执行" in detail.text
    assert "重试" not in detail.text
    assert "retry" not in detail.text.lower()

    # 页面不是「按钮藏起来了」：重试接口本身也不存在。
    retry = center.post(
        "/api/v1/admin/tasks/t-unknown/retry", headers=admin_headers, json={"reason": "x"}
    )
    assert retry.status_code == 404
    assert all(
        "retry" not in getattr(route, "path", "").lower() for route in _mounted_routes(center.app)
    )


# --------------------------------------------------------------- ADMIN-010


_FORBIDDEN_PAGE_TOKENS = (
    "sqlite3",
    "SingleWriter",
    "from coglink.common.db",
    "SELECT ",
    "INSERT ",
    "UPDATE ",
    "DELETE FROM",
)


def test_admin_010_page_module_has_no_database_access() -> None:
    """grep 证据：页面模块不出现数据库驱动、写者或 SQL。"""
    assert PAGES_MODULE.is_file(), f"页面模块不存在：{PAGES_MODULE}"
    source = PAGES_MODULE.read_text(encoding="utf-8")
    hits = [token for token in _FORBIDDEN_PAGE_TOKENS if token in source]
    assert hits == [], f"页面模块出现直连数据库痕迹：{hits}"


def test_admin_010_data_requests_only_hit_admin_api(
    center: TestClient,
    admin_headers: dict[str, str],
    write_forward: Callable[..., int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """请求日志证据：页面取数只打 `/api/v1/admin/*`。"""
    _insert_task(write_forward, task_id="t-page-log")

    with caplog.at_level(logging.INFO, logger="coglink.center.admin.pages"):
        response = center.get(PAGE_TASKS, headers=admin_headers)

    assert response.status_code == 200, response.text
    assert "t-page-log" in response.text

    paths: list[str] = []
    for record in caplog.records:
        fields = getattr(record, "coglink_fields", None)
        if isinstance(fields, dict) and "path" in fields:
            paths.append(str(fields["path"]))
    assert "/api/v1/admin/tasks" in paths
    assert all(path.startswith("/api/v1/admin/") for path in paths)


# ------------------------------------------------------------------ SEC-008


_SCRIPT = "<script>alert('x')</script>"
_IMAGE = "<img src=x onerror=alert(1)>"


def test_sec_008_task_fields_are_escaped(
    center: TestClient,
    admin_headers: dict[str, str],
    write_forward: Callable[..., int],
) -> None:
    """列表与详情都不执行脚本：原文只能以实体形式出现。"""
    _insert_task(
        write_forward,
        task_id="t-xss",
        action=_SCRIPT,
        device_id=_IMAGE,
    )

    for path in (PAGE_TASKS, PAGE_TASK_DETAIL.format(task_id="t-xss")):
        response = center.get(path, headers=admin_headers)
        assert response.status_code == 200, response.text
        assert _SCRIPT not in response.text
        assert _IMAGE not in response.text
        assert "&lt;script&gt;" in response.text
        assert "&lt;img" in response.text


def test_sec_008_page_never_contains_known_template_syntax(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """没有模板引擎：响应里不该出现未渲染的占位符（`{{` / `${`）。"""
    response = center.get(PAGE_TASKS, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert not re.search(r"\{\{|\$\{", response.text)
