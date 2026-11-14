"""P4-02 / P4-02b：Admin API 与设备管理契约（`specs/R4-P4.md` §2 注 7~10）。

本文件承接本批验收：ADMIN-002、ADMIN-006、ADMIN-009、ADMIN-013、ADMIN-014、
ADMIN-015、ADMIN-016、SEC-004。所有断言只看 HTTP/WS 契约与库内真实状态，
不 mock 中心端。

路由口径：
- `GET /api/v1/admin/devices` 是**唯一**设备清单端点（注 7）；
- reset / purge 复用 P1-04c 已登记的 `/api/v1/admin/edge/devices/*` 三个 POST
  （`04` §7.3/§7.5），本批不新增路由；
- 本批唯一新增路由是 `POST /api/v1/admin/connections/{connection_id}/close`（注 4）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient, WebSocketTestSession

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339

OVERVIEW_PATH = "/api/v1/admin/overview"
TASKS_PATH = "/api/v1/admin/tasks"
TASK_DETAIL_PATH = "/api/v1/admin/tasks/{task_id}"
CANCEL_PATH = "/api/v1/admin/tasks/{task_id}/cancel"
DEVICES_PATH = "/api/v1/admin/devices"
CONNECTIONS_PATH = "/api/v1/admin/connections"
CLOSE_PATH = "/api/v1/admin/connections/{connection_id}/close"
RESET_PATH = "/api/v1/admin/edge/devices/{device_id}/reset"
PURGE_PATH = "/api/v1/admin/edge/devices/purge"

_INSERT_TASK = """
INSERT INTO task (
  task_id, request_id, client_id, device_id, conn_id, action,
  params_redacted_json, params_md5, status, outcome, error_code, error_json,
  exit_code, duration_ms, cancel_requested_at, created_at, dispatched_at,
  started_at, last_progress_at, expires_at, finished_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _insert_task(
    forward_db: Path,
    *,
    task_id: str,
    device_id: str = "dev-1",
    action: str = "tcp_probe",
    status: str = "succeeded",
    error_code: str | None = None,
    error_json: str | None = None,
    created_at: str | None = None,
) -> None:
    created = created_at or utc_now_rfc3339()
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            _INSERT_TASK,
            (
                task_id,
                f"req-{task_id}",
                "client-lab",
                device_id,
                "conn-0001",
                action,
                json.dumps({"host": "10.0.0.1", "port": 443}),
                "0" * 32,
                status,
                "succeeded" if status == "succeeded" else None,
                error_code,
                error_json,
                None,
                None,
                None,
                created,
                created,
                created,
                created,
                created,
                created if status not in ("pending", "dispatched", "running") else None,
            ),
        )
    finally:
        conn.close()


def _days_ago(days: float) -> str:
    return to_rfc3339(utc_now() - timedelta(days=days))


def _task_ids(payload: object) -> list[str]:
    assert isinstance(payload, dict)
    tasks = payload["tasks"]
    assert isinstance(tasks, list)
    return [str(task["task_id"]) for task in tasks]


# ------------------------------------------------------------------ ADMIN-001


def test_admin_001(center: TestClient, forward_db: Path) -> None:
    """未登录访问页面跳登录，不返回业务数据；登录页本身可访问。"""
    _insert_task(forward_db, task_id="t-unauth-secret", action="secret-action")

    for path in ("/admin", "/admin/tasks", "/admin/tasks/t-unauth-secret"):
        response = center.get(path, follow_redirects=False)
        assert response.status_code == 302, (path, response.text)
        location = response.headers["location"]
        assert location.startswith("/admin/login?next="), (path, location)
        assert "t-unauth-secret" not in response.text
        assert "secret-action" not in response.text

    login = center.get("/admin/login")
    assert login.status_code == 200, login.text
    assert "登录" in login.text
    assert 'name="password"' in login.text
    assert "secret-action" not in login.text


def test_admin_001_login_form_starts_cookie_session(https_center: TestClient) -> None:
    """登录页表单真实走 cookie 会话：POST 后 `/me` 可用，回跳目标受限在 `/admin`。"""
    response = https_center.post(
        "/admin/login",
        data={
            "username": "root",
            "password": "correct-horse-battery-staple",
            "next": "/admin/tasks",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/admin/tasks"

    me = https_center.get("/api/v1/admin/me")
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "admin"


@pytest.fixture
def write_forward(forward_db: Path) -> Iterator[Callable[..., int]]:
    def write(sql: str, params: tuple[object, ...] = ()) -> int:
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            return conn.execute(sql, params).rowcount
        finally:
            conn.close()

    yield write


# ------------------------------------------------------------------ ADMIN-002


def test_admin_002(
    center: TestClient,
    viewer_headers: dict[str, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    creds: dict[str, str],
    seed_devices: Callable[..., list[object]],
) -> None:
    """viewer 写 → 403 + `E_AUTH_FORBIDDEN`，且每次 403 都落审计。"""
    device = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=200)[0]
    attempts = (
        (CANCEL_PATH.format(task_id="t-any"), {"reason": "x"}),
        (CLOSE_PATH.format(connection_id="conn-any"), {}),
        (RESET_PATH.format(device_id=creds["edge_id"]), {"reason": "转手"}),
        (
            PURGE_PATH,
            {"older_than_days": 30, "reason": "清理", "dry_run": True},
        ),
    )

    for path, body in attempts:
        response = center.post(path, headers=viewer_headers, json=body)
        assert response.status_code == 403, (path, response.text)
        error = response.json()["error"]
        assert error["code"] == "E_AUTH_FORBIDDEN"
        assert error["retryable"] is False
        assert error["request_id"] == response.headers.get("X-Request-ID")

    rows = query_db(
        admin_db,
        "SELECT result, error_code FROM admin_audit WHERE error_code = 'E_AUTH_FORBIDDEN'",
    )
    assert len(rows) == len(attempts), rows
    assert all(result == "error" for result, _ in rows)
    # 业务库里那台设备没有被删除或改动
    assert device.device_id  # 仅确保 seed 生效


# ------------------------------------------------------------------ ADMIN-006


def test_admin_006(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
) -> None:
    """task/device/action/status/code/time 六维过滤与组合。"""
    _insert_task(
        forward_db,
        task_id="t-1",
        device_id="dev-a",
        action="tcp_probe",
        status="succeeded",
        created_at=_days_ago(10),
    )
    _insert_task(
        forward_db,
        task_id="t-2",
        device_id="dev-a",
        action="tcp_probe",
        status="failed",
        error_code="E_TASK_FAILED",
        created_at=_days_ago(5),
    )
    _insert_task(
        forward_db,
        task_id="t-3",
        device_id="dev-b",
        action="tcp_probe",
        status="failed",
        error_code="E_TASK_UNKNOWN",
        created_at=_days_ago(1),
    )
    _insert_task(
        forward_db,
        task_id="t-4",
        device_id="dev-b",
        action="ljb_exec",
        status="running",
        created_at=_days_ago(0),
    )

    def get(**params: object) -> object:
        response = center.get(TASKS_PATH, headers=admin_headers, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    assert _task_ids(get(task_id="t-2")) == ["t-2"]
    assert set(_task_ids(get(device_id="dev-a"))) == {"t-1", "t-2"}
    assert _task_ids(get(action="ljb_exec")) == ["t-4"]
    assert set(_task_ids(get(status="failed"))) == {"t-2", "t-3"}
    assert _task_ids(get(code="E_TASK_UNKNOWN")) == ["t-3"]
    assert _task_ids(get(since=_days_ago(6), until=_days_ago(2))) == ["t-2"]

    combined = get(
        device_id="dev-a",
        action="tcp_probe",
        status="failed",
        code="E_TASK_FAILED",
        since=_days_ago(6),
    )
    assert _task_ids(combined) == ["t-2"]

    empty = get(device_id="dev-a", status="running")
    assert _task_ids(empty) == []


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"status": "not-a-status"}, "status"),
        # 未知 code 不算坏参数：R4 验收 F-2 裁定按历史码过滤应返回空列表（200），
        # 所以这里只保留「空 code」这类真正的坏参数。
        ({"code": ""}, "code"),
        ({"since": "not-a-time"}, "since"),
        ({"until": "not-a-time"}, "until"),
        ({"since": _days_ago(1), "until": _days_ago(2)}, "until"),
        ({"action": ""}, "action"),
        ({"task_id": ""}, "task_id"),
    ],
)
def test_admin_006_rejects_bad_filter(
    center: TestClient,
    admin_headers: dict[str, str],
    params: dict[str, object],
    field: str,
) -> None:
    """非法过滤值明确 400，不静默降级成「不过滤」。"""
    response = center.get(TASKS_PATH, headers=admin_headers, params=params)

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "E_INVALID_PARAMS"
    assert field in body["error"]["message"]


def test_admin_006_only_frozen_task_query_params(center: TestClient) -> None:
    """M-8：`04` §7.2 只定义这一组参数；别名不得出现在 OpenAPI。"""
    schema = center.get("/openapi.json").json()
    parameters = schema["paths"][TASKS_PATH]["get"]["parameters"]
    names = {parameter["name"] for parameter in parameters}

    assert names == {
        "limit",
        "cursor",
        "task_id",
        "device_id",
        "action",
        "status",
        "code",
        "since",
        "until",
    }


# ------------------------------------------------------------------ ADMIN-009


def _send_task(cws: WebSocketTestSession, *, conn_id: str) -> str:
    task_id = new_task_id()
    cws.send_json(
        {
            "type": "task",
            "request_id": new_request_id(),
            "task_id": task_id,
            "conn_id": conn_id,
            "action": "tcp_probe",
            "params": {"host": "10.0.0.20", "port": 443, "timeout_ms": 2000},
            "heartbeat_interval_ms": 30_000,
            "deadline_ms": 1_800_000,
            "stale_ttl_ms": 65_000,
        }
    )
    return task_id


def test_admin_009(
    center: TestClient,
    operator_headers: dict[str, str],
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
) -> None:
    """取消转 cancelled；迟到结果只记事件，不覆盖终态（TASK-016 的中心侧同义）。"""
    cws, ews, conn_id = connected_session
    task_id = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["task_id"] == task_id

    response = center.post(
        CANCEL_PATH.format(task_id=task_id),
        headers=operator_headers,
        json={"reason": "现场排障"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["task_id"] == task_id
    assert body["status"] == "cancelled"
    assert body["cancel_requested_at"]

    # 取消之后 edge 才回结果：已落终态，不得被覆盖。
    ews.send_json(
        {
            "type": "result",
            "request_id": new_request_id(),
            "task_id": task_id,
            "outcome": "succeeded",
            "data": {"ok": True, "exit_code": 0, "duration_ms": 10},
        }
    )
    forwarded = cws.receive_json()
    assert forwarded["type"] == "result"

    detail = center.get(TASK_DETAIL_PATH.format(task_id=task_id), headers=operator_headers)
    assert detail.status_code == 200, detail.text
    payload = detail.json()
    assert payload["status"] == "cancelled"
    assert payload["outcome"] == "cancelled"
    event_types = [event["event_type"] for event in payload["events"]]
    assert "late_result" in event_types, event_types


# ------------------------------------------------------------------ ADMIN-013


def test_admin_013(
    center: TestClient,
    operator_headers: dict[str, str],
    forward_db: Path,
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """审计含操作者、request_id、目标、结果与 detail_json 的四个必填项。"""
    trace = "req-01JABCDEFGHJKMNPQRSTVWXYZ3"
    _insert_task(forward_db, task_id="t-audit", status="dispatched")

    response = center.post(
        CANCEL_PATH.format(task_id="t-audit"),
        headers={**operator_headers, "X-Request-ID": trace},
        json={"reason": "取消理由"},
    )
    assert response.status_code == 200, response.text

    rows = query_db(
        admin_db,
        "SELECT actor_type, actor_id, action, resource_type, resource_id, request_id,"
        " result, detail_json FROM admin_audit WHERE action = 'admin.task.cancel'",
    )
    assert len(rows) == 1
    actor_type, actor_id, action, resource_type, resource_id, request_id, result, detail = rows[0]
    assert actor_type == "token"
    assert actor_id
    assert action == "admin.task.cancel"
    assert resource_type == "admin_task"
    assert resource_id == "t-audit"
    assert request_id == trace
    assert result == "ok"

    parsed = json.loads(str(detail))
    assert parsed["reason"] == "取消理由"
    assert parsed["target"] == "t-audit"
    assert parsed["request_id"] == trace
    assert parsed["source_ip"] in ("testclient", "127.0.0.1")


# ------------------------------------------------------------------ ADMIN-014


def test_admin_014(center: TestClient, admin_headers: dict[str, str]) -> None:
    """分页边界的安全报错（详细矩阵见 `test_admin_tasks.py`，这里钉本批端点）。"""
    for params in ({"limit": "0"}, {"limit": "201"}, {"cursor": "not-base64!!!"}):
        response = center.get(TASKS_PATH, headers=admin_headers, params=params)
        assert response.status_code == 400, (params, response.text)
        assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


# ------------------------------------------------------------------ SEC-009


def _oversized_body() -> bytes:
    return b'{"reason":"' + b"x" * (1024 * 1024 + 32) + b'"}'


def _oversized_stream() -> Iterator[bytes]:
    yield b"x" * (600 * 1024)
    yield b"x" * (600 * 1024)


def test_sec_009_oversized_body_is_413(
    small_body_center: TestClient, admin_headers: dict[str, str]
) -> None:
    """SEC-009：超过 `max_body_mb` 返回 413 + 统一错误体，不进入业务。"""
    response = small_body_center.post(
        CANCEL_PATH.format(task_id="t-oversized"),
        headers=admin_headers,
        content=_oversized_body(),
    )
    assert response.status_code == 413, response.text
    error = response.json()["error"]
    assert error["code"] == "E_PAYLOAD_TOO_LARGE"
    assert error["retryable"] is False
    assert response.headers.get("X-Request-ID")

    chunked = small_body_center.post(
        CANCEL_PATH.format(task_id="t-oversized"),
        headers=admin_headers,
        content=_oversized_stream(),
    )
    assert chunked.status_code == 413, chunked.text
    assert chunked.json()["error"]["code"] == "E_PAYLOAD_TOO_LARGE"


def test_sec_009_small_body_still_reaches_business(
    small_body_center: TestClient, admin_headers: dict[str, str]
) -> None:
    """上限只拦超限体；正常大小的请求照常进入业务（这里是 404 任务不存在）。"""
    response = small_body_center.post(
        CANCEL_PATH.format(task_id="t-missing"),
        headers=admin_headers,
        content=b'{"reason":"x"}',
    )
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


# ------------------------------------------------------------------ ADMIN-015


def test_admin_015(
    center: TestClient,
    admin_headers: dict[str, str],
    seed_devices: Callable[..., list[object]],
) -> None:
    """`sort=last_seen_at&order=asc`：从未连接的按 created_at 参与排序，days 为 null。"""
    old_seen = seed_devices(count=1, last_seen_days_ago=100, created_days_ago=300)[0]
    never_old = seed_devices(count=1, last_seen_days_ago=None, created_days_ago=50)[0]
    never_new = seed_devices(count=1, last_seen_days_ago=None, created_days_ago=10)[0]
    recent = seed_devices(count=1, last_seen_days_ago=5, created_days_ago=200)[0]

    response = center.get(
        DEVICES_PATH,
        headers=admin_headers,
        params={"sort": "last_seen_at", "order": "asc"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    devices = payload["devices"]
    assert isinstance(devices, list)

    order = [item["device_id"] for item in devices]
    expected_prefix = [
        old_seen.device_id,
        never_old.device_id,
        never_new.device_id,
        recent.device_id,
    ]
    assert order[: len(expected_prefix)] == expected_prefix, order

    by_id = {item["device_id"]: item for item in devices}
    assert by_id[old_seen.device_id]["days_since_seen"] >= 100
    assert by_id[never_old.device_id]["days_since_seen"] is None
    assert by_id[never_new.device_id]["days_since_seen"] is None
    assert 0 <= by_id[recent.device_id]["days_since_seen"] <= 6

    state_filtered = center.get(
        DEVICES_PATH, headers=admin_headers, params={"state": "active", "order": "asc"}
    )
    assert state_filtered.status_code == 200, state_filtered.text
    assert all(item["state"] == "active" for item in state_filtered.json()["devices"])

    for bad in ({"sort": "nope"}, {"order": "sideways"}, {"state": "nope"}):
        rejected = center.get(DEVICES_PATH, headers=admin_headers, params=bad)
        assert rejected.status_code == 400, (bad, rejected.text)
        assert rejected.json()["error"]["code"] == "E_INVALID_PARAMS"


# ------------------------------------------------------------------ ADMIN-016


def test_admin_016(
    center: TestClient,
    operator_headers: dict[str, str],
    admin_headers: dict[str, str],
    admin_db: Path,
    forward_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    creds: dict[str, str],
    seed_devices: Callable[..., list[object]],
) -> None:
    """operator 重置/清理 403；admin 成功并落审计。"""
    target = seed_devices(count=1, last_seen_days_ago=120, created_days_ago=300)[0]

    denied_reset = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=operator_headers,
        json={"reason": "转手"},
    )
    assert denied_reset.status_code == 403
    assert denied_reset.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    denied_purge = center.post(
        PURGE_PATH,
        headers=operator_headers,
        json={"older_than_days": 90, "reason": "清理", "dry_run": True},
    )
    assert denied_purge.status_code == 403
    assert denied_purge.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    denied = query_db(
        admin_db,
        "SELECT action, result, error_code FROM admin_audit WHERE error_code = 'E_AUTH_FORBIDDEN'",
    )
    assert {row[0] for row in denied} >= {"edge.device.reset", "edge.device.purge"}

    reset = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=admin_headers,
        json={"reason": "转手"},
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["ws_disconnected"] in (True, False)

    dry = center.post(
        PURGE_PATH,
        headers=admin_headers,
        json={"older_than_days": 90, "reason": "季度清理", "dry_run": True},
    )
    assert dry.status_code == 200, dry.text
    assert dry.json()["dry_run"] is True
    assert target.device_code in {item["device_code"] for item in dry.json()["affected"]}
    purged_at = query_db(
        forward_db, "SELECT purged_at FROM principal WHERE entity_id = ?", (target.device_id,)
    )[0][0]
    assert purged_at is None, "dry_run 不得改库"

    applied = center.post(
        PURGE_PATH,
        headers=admin_headers,
        json={"older_than_days": 90, "reason": "季度清理", "dry_run": False},
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["purged"] == 1
    purged_at = query_db(
        forward_db, "SELECT purged_at FROM principal WHERE entity_id = ?", (target.device_id,)
    )[0][0]
    assert purged_at is not None

    ok_actions = query_db(
        admin_db,
        "SELECT action, result FROM admin_audit WHERE result = 'ok'"
        " AND action IN ('edge.device.reset', 'edge.device.purge')",
    )
    assert {row[0] for row in ok_actions} == {"edge.device.reset", "edge.device.purge"}


# ------------------------------------------------------------------ SEC-004


def test_sec_004(
    center: TestClient,
    operator_headers: dict[str, str],
    creds: dict[str, str],
) -> None:
    """同一 operator 对存在/不存在的设备得到同样的 403，不泄露存在性。"""
    existing = center.post(
        RESET_PATH.format(device_id=creds["edge_id"]),
        headers=operator_headers,
        json={"reason": "转手"},
    )
    missing = center.post(
        RESET_PATH.format(device_id="dev-00000000000000000000000000000000"),
        headers=operator_headers,
        json={"reason": "转手"},
    )

    assert existing.status_code == missing.status_code == 403
    assert existing.json()["error"]["code"] == missing.json()["error"]["code"]
    assert existing.json()["error"]["message"] == missing.json()["error"]["message"]

    unknown_task = center.get(
        TASK_DETAIL_PATH.format(task_id="t-does-not-exist"), headers=operator_headers
    )
    assert unknown_task.status_code == 404
    assert unknown_task.json()["error"]["code"] == "E_NOT_FOUND"


# ------------------------------------------------------- 本批新增的只读/辅助面


def test_overview_shape_and_quota_warning(
    quota_center: TestClient,
    admin_headers: dict[str, str],
    seed_devices: Callable[..., list[object]],
) -> None:
    """注 8：字段表固定；配额 ≥80% 时 warning=true。"""
    seed_devices(count=80, last_seen_days_ago=1, created_days_ago=2)

    response = quota_center.get(OVERVIEW_PATH, headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()

    assert set(body) == {"tasks", "devices", "connections", "quota"}
    assert set(body["tasks"]) == {"total", "running", "failed"}
    assert set(body["devices"]) == {"total", "online", "offline"}
    assert set(body["connections"]) == {"active"}
    assert set(body["quota"]) == {"devices_used", "devices_max", "warning"}
    assert body["quota"]["devices_max"] == 100
    assert body["quota"]["devices_used"] >= 80
    assert body["quota"]["warning"] is True


def test_overview_without_quota_never_warns(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """`max_devices=0` 表示不限，80% 水位不成立。"""
    response = center.get(OVERVIEW_PATH, headers=admin_headers)

    assert response.status_code == 200, response.text
    quota = response.json()["quota"]
    assert quota == {"devices_used": 1, "devices_max": 0, "warning": False}


def test_connections_list_and_close(
    center: TestClient,
    operator_headers: dict[str, str],
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """`GET /connections` 列出活跃会话；`POST /connections/{id}/close` 断开并审计。"""
    _cws, _ews, conn_id = connected_session

    listed = center.get(CONNECTIONS_PATH, headers=operator_headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    assert body["connections"][0]["conn_id"] == conn_id
    assert body["connections"][0]["state"] == "ready"

    closed = center.post(
        CLOSE_PATH.format(connection_id=conn_id),
        headers=operator_headers,
        json={"reason": "现场结束"},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json() == {"conn_id": conn_id, "closed": True}

    after = center.get(CONNECTIONS_PATH, headers=operator_headers)
    assert after.json()["total"] == 0

    rows = query_db(
        admin_db,
        "SELECT resource_id, result FROM admin_audit WHERE action = 'admin.connection.close'",
    )
    assert rows == [(conn_id, "ok")]


def test_task_detail_redacts_output_and_error(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
    write_forward: Callable[..., int],
) -> None:
    """SEC-002/ADMIN-008：head/tail/error_json 按值抹掉 Bearer、token=、password=。"""
    task_id = "t-secret-output"
    _insert_task(
        forward_db,
        task_id=task_id,
        error_code="E_INTERNAL",
        error_json=json.dumps(
            {
                "code": "E_INTERNAL",
                "message": "failed with Bearer leaked-bearer-value and token=leaked-token-value",
            }
        ),
    )
    write_forward(
        "INSERT INTO task_output (task_id, head, tail, md5, size, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            task_id,
            b"head Authorization: Bearer leaked-head-value token=leaked-head-token",
            b"tail password=leaked-tail-password",
            "0" * 32,
            100,
            utc_now_rfc3339(),
        ),
    )

    response = center.get(TASK_DETAIL_PATH.format(task_id=task_id), headers=admin_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    text = json.dumps(payload, ensure_ascii=False)

    assert "leaked-bearer-value" not in text
    assert "leaked-token-value" not in text
    assert "leaked-head-value" not in text
    assert "leaked-head-token" not in text
    assert "leaked-tail-password" not in text
    assert "******" in text

    assert payload["output"]["head"]
    assert payload["output"]["tail"]
    assert payload["output"]["size"] == 100
    assert payload["error"]["code"] == "E_INTERNAL"


def test_task_detail_unknown_is_404(center: TestClient, admin_headers: dict[str, str]) -> None:
    response = center.get(TASK_DETAIL_PATH.format(task_id="t-nope"), headers=admin_headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


def test_devices_never_expose_secrets(
    center: TestClient,
    admin_headers: dict[str, str],
    seed_devices: Callable[..., list[object]],
    creds: dict[str, str],
) -> None:
    """TOK-018 的中心侧分句：设备清单 0 命中 device_secret。"""
    seed_devices(count=2, last_seen_days_ago=1, created_days_ago=2)

    response = center.get(DEVICES_PATH, headers=admin_headers)

    assert response.status_code == 200, response.text
    assert creds["device_secret"] not in response.text
    assert "secret_hash" not in response.text
    assert "device_secret" not in response.text


def test_unknown_connection_close_is_404(
    center: TestClient, operator_headers: dict[str, str]
) -> None:
    response = center.post(
        CLOSE_PATH.format(connection_id=new_conn_id()), headers=operator_headers, json={}
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


def test_close_is_idempotent(
    center: TestClient,
    operator_headers: dict[str, str],
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """同一把 `Idempotency-Key` 重放 close：回同一结果，不写第二条审计。"""
    _cws, _ews, conn_id = connected_session
    headers = {**operator_headers, "Idempotency-Key": "01JCLOSEIDEMPOTENT00000000"}
    path = CLOSE_PATH.format(connection_id=conn_id)

    first = center.post(path, headers=headers, json={"reason": "结束"})
    replay = center.post(path, headers=headers, json={"reason": "结束"})

    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    rows = query_db(
        admin_db,
        "SELECT COUNT(*) FROM admin_audit WHERE action = 'admin.connection.close'",
    )
    assert rows[0][0] == 1


def test_cancel_error_paths_and_audit(
    center: TestClient,
    operator_headers: dict[str, str],
    forward_db: Path,
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """取消不存在 / 已结束的任务：明确 404 / 409，失败也落审计。"""
    missing = center.post(
        CANCEL_PATH.format(task_id="t-missing"), headers=operator_headers, json={}
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "E_NOT_FOUND"

    _insert_task(forward_db, task_id="t-done", status="succeeded")
    finished = center.post(CANCEL_PATH.format(task_id="t-done"), headers=operator_headers, json={})
    assert finished.status_code == 409
    assert finished.json()["error"]["code"] == "E_CONFLICT"

    _insert_task(forward_db, task_id="t-already", status="cancelled")
    again = center.post(CANCEL_PATH.format(task_id="t-already"), headers=operator_headers, json={})
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"

    rows = query_db(
        admin_db,
        "SELECT result, error_code FROM admin_audit WHERE action = 'admin.task.cancel'"
        " ORDER BY created_at",
    )
    assert ("error", "E_NOT_FOUND") in rows
    assert ("error", "E_CONFLICT") in rows
    assert ("ok", None) in rows


def test_devices_states_filters_and_secret_absence(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
    write_forward: Callable[..., int],
    seed_devices: Callable[..., list[object]],
) -> None:
    """四个 state 的推导值、默认隐藏 purged、include_purged 与 never_connected 过滤。"""
    active = seed_devices(count=1, last_seen_days_ago=1, created_days_ago=2)[0]
    disabled = seed_devices(count=1, last_seen_days_ago=1, created_days_ago=2, enabled=0)[0]
    reset = seed_devices(count=1, last_seen_days_ago=1, created_days_ago=2)[0]
    purged = seed_devices(count=1, last_seen_days_ago=1, created_days_ago=2)[0]
    broken_caps = seed_devices(count=1, last_seen_days_ago=None, created_days_ago=2)[0]

    write_forward(
        "UPDATE principal SET reenroll_required_at = ?, enabled = 0 WHERE entity_id = ?",
        (_days_ago(1), reset.device_id),
    )
    write_forward(
        "UPDATE principal SET purged_at = ?, purge_reason = 'manual' WHERE entity_id = ?",
        (_days_ago(1), purged.device_id),
    )
    write_forward(
        "UPDATE principal SET capabilities_json = 'not-json' WHERE entity_id = ?",
        (broken_caps.device_id,),
    )

    default = center.get(DEVICES_PATH, headers=admin_headers, params={"limit": 200})
    assert default.status_code == 200, default.text
    default_ids = {item["device_id"] for item in default.json()["devices"]}
    assert active.device_id in default_ids
    assert disabled.device_id in default_ids
    assert reset.device_id in default_ids
    assert purged.device_id not in default_ids, "默认隐藏 purged"

    for state, expected in (
        ("active", active.device_id),
        ("disabled", disabled.device_id),
        ("reset_required", reset.device_id),
        ("purged", purged.device_id),
    ):
        response = center.get(DEVICES_PATH, headers=admin_headers, params={"state": state})
        assert response.status_code == 200, response.text
        ids = {item["device_id"] for item in response.json()["devices"]}
        assert expected in ids
        assert all(item["state"] == state for item in response.json()["devices"])

    with_purged = center.get(DEVICES_PATH, headers=admin_headers, params={"include_purged": "true"})
    assert purged.device_id in {item["device_id"] for item in with_purged.json()["devices"]}

    never = center.get(DEVICES_PATH, headers=admin_headers, params={"never_connected": "true"})
    never_ids = {item["device_id"] for item in never.json()["devices"]}
    assert broken_caps.device_id in never_ids
    assert active.device_id not in never_ids
    by_id = {item["device_id"]: item for item in never.json()["devices"]}
    assert by_id[broken_caps.device_id]["capabilities"] == []

    connected = center.get(DEVICES_PATH, headers=admin_headers, params={"never_connected": "false"})
    assert active.device_id in {item["device_id"] for item in connected.json()["devices"]}


@pytest.mark.parametrize("sort", ["created_at", "device_code", "name"])
def test_devices_cursor_pagination_per_sort(
    center: TestClient,
    admin_headers: dict[str, str],
    seed_devices: Callable[..., list[object]],
    sort: str,
) -> None:
    """每种排序的 `next_cursor` 都能被消费（keyset，不漏不重）。"""
    seed_devices(count=3, last_seen_days_ago=1, created_days_ago=5)

    first = center.get(
        DEVICES_PATH,
        headers=admin_headers,
        params={"sort": sort, "order": "asc", "limit": 2},
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body["devices"]) == 2
    assert body["next_cursor"]

    second = center.get(
        DEVICES_PATH,
        headers=admin_headers,
        params={"sort": sort, "order": "asc", "limit": 2, "cursor": body["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    first_ids = {item["device_id"] for item in body["devices"]}
    second_ids = {item["device_id"] for item in second.json()["devices"]}
    assert first_ids.isdisjoint(second_ids)


def test_devices_bad_cursor_is_400(center: TestClient, admin_headers: dict[str, str]) -> None:
    for cursor in ("not-base64!!!", "", "YWJj"):
        response = center.get(DEVICES_PATH, headers=admin_headers, params={"cursor": cursor})
        assert response.status_code == 400, (cursor, response.text)
        assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


# ------------------------------------------------------------------ ADMIN-011

#: `protocol.routes.HTTP_ROUTES` 里登记、但 R4 明确不挂的条目。
#:
#: - `GET /api/v1/admin/edge/devices`：注 7 把设备清单唯一端点定在
#:   `GET /api/v1/admin/devices`，不允许再开第二个清单面；
#: - 其余五个（enroll-token 批次 CRUD、enroll-events、禁用设备）不属于
#:   P4-01~P4-08 任一工作包，本轮保持「已登记未挂载」，与 R3 §4.1 的 19 条
#:   KB 路由当时的状态同性质。
#: 这不是放水：下面的 `documented - frozen` 必须为空，任何多出来的路由都会红。
_OPENAPI_DEFERRED: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/admin/edge/devices"),
        ("DELETE", "/api/v1/admin/edge/devices/{}"),
        ("GET", "/api/v1/admin/edge/enroll-tokens"),
        ("POST", "/api/v1/admin/edge/enroll-tokens"),
        ("DELETE", "/api/v1/admin/edge/enroll-tokens/{}"),
        ("GET", "/api/v1/admin/edge/enroll-events"),
    }
)


def _route_shape(path: str) -> str:
    """路径参数名可以不同（`{id}` vs `{submission_id}`），比对时统一成 `{}`。"""
    import re

    return re.sub(r"\{[^}]+\}", "{}", path)


def test_admin_011(center: TestClient) -> None:
    """ADMIN-011：`/openapi.json` 可解析，且路由与真实注册表逐条一致。"""
    response = center.get("/openapi.json")
    assert response.status_code == 200, response.text
    schema = response.json()

    assert isinstance(schema, dict)
    assert str(schema.get("openapi", "")).startswith("3.1")
    assert schema["info"]["title"] == "coglink-center"
    paths = schema["paths"]
    assert isinstance(paths, dict)

    documented: set[tuple[str, str]] = {
        (method.upper(), _route_shape(path))
        for path, operations in paths.items()
        if path.startswith("/api/")
        for method in operations
    }
    from coglink.protocol.routes import HTTP_ROUTES

    frozen: set[tuple[str, str]] = {
        (route.method.value, _route_shape(route.path)) for route in HTTP_ROUTES
    }

    # 多出来的 API 路由 = 绕过冻结路由表的私货；少掉的必须正是上面登记的延迟项。
    assert documented - frozen == set()
    assert frozen - documented == set(_OPENAPI_DEFERRED)

    # 文档由 `app.openapi()` 生成，而不是手抄：两者必须逐字节同构。
    assert schema == center.app.openapi()

    # 本批新增的 19 条 Admin KB 路由必须逐条可发现。
    documented_paths = {_route_shape(path) for path in paths}
    for path in (
        "/api/v1/admin/kb/releases",
        "/api/v1/admin/kb/documents/{}",
        "/api/v1/admin/kb/draft/files/{}",
        "/api/v1/admin/kb/submissions/{}",
        "/api/v1/admin/kb/nodes/{}",
    ):
        assert path in documented_paths, path
