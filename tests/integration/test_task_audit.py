"""P2-08：任务审计与两条只读查询（`04` §7.3、`11` §3.2、`05` §六/§七）。

三条外部契约：

1. **只读**：只有 `GET /api/v1/admin/tasks` 与 `GET /api/v1/admin/tasks/{task_id}`。
   `POST .../cancel` 属 P4-02，这里断言它**不存在**（不是「返回 403」，是压根没注册）。
2. **审计完整**：详情返回 `task` 行 + `task_event` 时间线，`params` 是**已脱敏**的投影。
3. **分页稳定**：keyset 分页，`next_cursor` 可续，翻页不漏不重。

数据用 `write_db` 夹具直接落库——本轮的查询层是纯 `SELECT`，测它不需要跑一遍
下发链路；链路本身已由 P2-02 / P2-03 的集成测试覆盖。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.time import to_rfc3339, utc_now

TASKS_PATH = "/api/v1/admin/tasks"
DETAIL_PATH = "/api/v1/admin/tasks/{task_id}"


@pytest.fixture
def write_db(forward_db: Path) -> Iterator[Callable[..., int]]:
    """直接往 forward 库写任务行（夹具造状态）。

    查询层是纯 `SELECT`，测它不需要跑一遍下发链路；链路本身已由 P2-02 / P2-03 覆盖。
    独立连接、`isolation_level=None`：与 `query_db` 同口径，写立刻可见。
    """

    def write(sql: str, params: tuple[object, ...] = ()) -> int:
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            return conn.execute(sql, params).rowcount
        finally:
            conn.close()

    yield write


_INSERT_TASK = """
INSERT INTO task (
  task_id, request_id, client_id, device_id, conn_id, action,
  params_redacted_json, params_md5, status, outcome, error_code, error_json,
  exit_code, duration_ms, cancel_requested_at, created_at, dispatched_at,
  started_at, last_progress_at, expires_at, finished_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _insert_task(
    write_db: Callable[..., int],
    *,
    task_id: str,
    created_at: str,
    status: str = "succeeded",
    outcome: str | None = "succeeded",
    device_id: str = "dev-1",
    action: str = "tcp_probe",
    params: dict[str, object] | None = None,
    error_code: str | None = None,
) -> None:
    """落一行任务。`params_redacted_json` 写的就是**脱敏后**的那份，与真实实现一致。"""
    write_db(
        _INSERT_TASK,
        (
            task_id,
            f"req-{task_id}",
            "client-lab",
            device_id,
            "conn-0001",
            action,
            json.dumps(params if params is not None else {"host": "10.0.0.1", "port": 443}),
            "0" * 32,
            status,
            outcome,
            error_code,
            None,
            None,
            None,
            None,
            created_at,
            created_at,
            created_at,
            created_at,
            created_at,
            created_at if status not in ("pending", "dispatched", "running") else None,
        ),
    )


def _insert_event(
    write_db: Callable[..., int],
    *,
    event_id: str,
    task_id: str,
    event_type: str,
    created_at: str,
    data: dict[str, object] | None = None,
) -> None:
    write_db(
        "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (event_id, task_id, event_type, None, json.dumps(data or {}), created_at),
    )


def _get(client: TestClient, path: str, headers: dict[str, str], **params: object) -> object:
    response = client.get(path, headers=headers, params=params)
    return response


# --------------------------------------------------------------------- 鉴权


def test_list_requires_admin(center: TestClient) -> None:
    """无凭据：401，body 是统一错误对象（不是框架默认的 `{"detail": ...}`）。"""
    response = _get(center, TASKS_PATH, {})

    assert response.status_code == 401  # type: ignore[union-attr]
    body = response.json()  # type: ignore[union-attr]
    assert "error" in body and "code" in body["error"]


def test_list_allows_operator_read(center: TestClient, operator_headers: dict[str, str]) -> None:
    """P4-02 起 operator 可读任务列表（`04` §7.4：viewer/operator 都能看业务列表）。"""
    response = _get(center, TASKS_PATH, operator_headers)

    assert response.status_code == 200  # type: ignore[union-attr]


def test_detail_requires_authentication(center: TestClient) -> None:
    response = _get(center, DETAIL_PATH.format(task_id="t-1"), {})

    assert response.status_code == 401  # type: ignore[union-attr]


# --------------------------------------------------------------------- P4-02 注册


def test_cancel_route_is_registered(center: TestClient, admin_headers: dict[str, str]) -> None:
    """P4-02 起取消端点存在；不存在的任务返回统一 404，而不是「路由不存在」。"""
    response = center.post(
        "/api/v1/admin/tasks/t-missing/cancel", headers=admin_headers, json={"reason": "x"}
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


def test_p4_02_read_routes_are_registered(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """P4-02 的只读业务路由与 P4-06 的审计查询都已注册。"""
    for path in (
        "/api/v1/admin/overview",
        "/api/v1/admin/connections",
        "/api/v1/admin/devices",
    ):
        response = center.get(path, headers=admin_headers)
        assert response.status_code == 200, f"{path} 应已注册"

    audit = center.get("/api/v1/admin/audit", headers=admin_headers)
    assert audit.status_code == 200, "审计查询属 P4-06，本批应已注册"
    assert isinstance(audit.json()["audits"], list)


# --------------------------------------------------------------------- 列表


def test_empty_list(center: TestClient, admin_headers: dict[str, str]) -> None:
    """空库：`tasks=[]`、`next_cursor=null`、`limit` 回显默认 50。"""
    response = _get(center, TASKS_PATH, admin_headers)

    assert response.status_code == 200  # type: ignore[union-attr]
    body = response.json()  # type: ignore[union-attr]
    assert body == {"tasks": [], "next_cursor": None, "limit": 50}


def test_list_is_newest_first(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """顺序固定 `created_at DESC, task_id DESC`——没有稳定排序的 keyset 会漏页。"""
    base = utc_now()
    for index in range(3):
        _insert_task(
            write_db,
            task_id=f"t-{index}",
            created_at=to_rfc3339(base + timedelta(seconds=index)),
        )

    body = _get(center, TASKS_PATH, admin_headers).json()  # type: ignore[union-attr]

    assert [item["task_id"] for item in body["tasks"]] == ["t-2", "t-1", "t-0"]


def test_list_row_shape(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """列表行不含 `params` 与事件——列表要小，够判断就行。"""
    _insert_task(write_db, task_id="t-1", created_at=to_rfc3339(utc_now()))

    body = _get(center, TASKS_PATH, admin_headers).json()  # type: ignore[union-attr]
    row = body["tasks"][0]

    assert set(row) == {
        "task_id",
        "request_id",
        "device_id",
        "conn_id",
        "action",
        "status",
        "outcome",
        "error_code",
        "exit_code",
        "duration_ms",
        "created_at",
        "dispatched_at",
        "finished_at",
    }


def test_list_filters_by_status(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    base = utc_now()
    _insert_task(write_db, task_id="t-ok", created_at=to_rfc3339(base), status="succeeded")
    _insert_task(
        write_db,
        task_id="t-fail",
        created_at=to_rfc3339(base + timedelta(seconds=1)),
        status="failed",
        outcome="failed",
        error_code="E_TASK_FAILED",
    )

    body = _get(center, TASKS_PATH, admin_headers, status="failed").json()  # type: ignore[union-attr]

    assert [item["task_id"] for item in body["tasks"]] == ["t-fail"]


def test_list_filters_by_device(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    base = utc_now()
    _insert_task(write_db, task_id="t-1", created_at=to_rfc3339(base), device_id="dev-1")
    _insert_task(
        write_db,
        task_id="t-2",
        created_at=to_rfc3339(base + timedelta(seconds=1)),
        device_id="dev-2",
    )

    body = _get(center, TASKS_PATH, admin_headers, device_id="dev-2").json()  # type: ignore[union-attr]

    assert [item["task_id"] for item in body["tasks"]] == ["t-2"]


def test_list_filters_by_historical_error_code(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """`code` 过滤只做非空/长度校验，不要求命中当前 `ErrorCode` 枚举。

    库里真实存在历史码（如 `E_TIMEOUT`）——它不在本版本的码表里，但查询是参数化的，
    未知值最多命中 0 条。把枚举当白名单会让这种最自然的 `failed + code` 查询变成 400。
    """
    base = utc_now()
    _insert_task(
        write_db,
        task_id="t-timeout",
        created_at=to_rfc3339(base),
        status="failed",
        outcome="failed",
        error_code="E_TIMEOUT",
    )
    _insert_task(
        write_db,
        task_id="t-ok",
        created_at=to_rfc3339(base + timedelta(seconds=1)),
        status="succeeded",
    )

    hit = _get(center, TASKS_PATH, admin_headers, code="E_TIMEOUT")
    assert hit.status_code == 200, hit.text  # type: ignore[union-attr]
    assert [item["task_id"] for item in hit.json()["tasks"]] == ["t-timeout"]  # type: ignore[union-attr]

    missing = _get(center, TASKS_PATH, admin_headers, code="E_NEVER_SEEN")
    assert missing.status_code == 200, missing.text  # type: ignore[union-attr]
    assert missing.json()["tasks"] == []  # type: ignore[union-attr]


def test_list_rejects_unknown_status(center: TestClient, admin_headers: dict[str, str]) -> None:
    """未知 `status` 判参数非法，不静默返回空列表。"""
    response = _get(center, TASKS_PATH, admin_headers, status="bogus")

    assert response.status_code == 400  # type: ignore[union-attr]
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"  # type: ignore[union-attr]


# --------------------------------------------------------------------- 分页


def test_pagination_covers_every_row_exactly_once(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """逐页翻完：并集等于全集、无重复、顺序不倒退。"""
    base = utc_now()
    total = 7
    for index in range(total):
        _insert_task(
            write_db,
            task_id=f"t-{index:02d}",
            created_at=to_rfc3339(base + timedelta(seconds=index)),
        )

    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, object] = {"limit": 3}
        if cursor is not None:
            params["cursor"] = cursor
        body = _get(center, TASKS_PATH, admin_headers, **params).json()  # type: ignore[union-attr]
        seen.extend(item["task_id"] for item in body["tasks"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
        assert pages < 10, "分页没有终点，说明 next_cursor 没在收窄"

    assert len(seen) == len(set(seen)), "翻页出现重复"
    assert seen == [f"t-{index:02d}" for index in reversed(range(total))], "顺序必须严格倒序"


def test_identical_timestamps_do_not_lose_rows(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """同一时刻的多笔任务：游标带 `task_id` 才不会漏页。

    这是 keyset 分页最容易做错的一处——只用 `created_at` 会跳掉同一时刻的其余行。
    """
    moment = to_rfc3339(utc_now())
    for index in range(4):
        _insert_task(write_db, task_id=f"t-{index}", created_at=moment)

    first = _get(center, TASKS_PATH, admin_headers, limit=2).json()  # type: ignore[union-attr]
    second = _get(center, TASKS_PATH, admin_headers, limit=2, cursor=first["next_cursor"]).json()  # type: ignore[union-attr]

    collected = [item["task_id"] for item in first["tasks"] + second["tasks"]]
    assert sorted(collected) == ["t-0", "t-1", "t-2", "t-3"], "同一时刻的四行必须全出现"


def test_last_page_has_no_cursor(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """刚好取完时不给 `next_cursor`——给了会让调用方再空翻一页。"""
    _insert_task(write_db, task_id="t-1", created_at=to_rfc3339(utc_now()))

    body = _get(center, TASKS_PATH, admin_headers, limit=1).json()  # type: ignore[union-attr]

    assert len(body["tasks"]) == 1
    assert body["next_cursor"] is None


# --------------------------------------------------------------------- 详情


def test_detail_carries_events(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """详情 = `task` 行 + `task_event` 时间线，事件按写入顺序升序。"""
    base = utc_now()
    _insert_task(write_db, task_id="t-1", created_at=to_rfc3339(base))
    _insert_event(
        write_db,
        event_id="e-1",
        task_id="t-1",
        event_type="dispatched",
        created_at=to_rfc3339(base + timedelta(milliseconds=10)),
    )
    _insert_event(
        write_db,
        event_id="e-2",
        task_id="t-1",
        event_type="result",
        created_at=to_rfc3339(base + timedelta(milliseconds=20)),
        data={"outcome": "succeeded"},
    )

    body = _get(center, DETAIL_PATH.format(task_id="t-1"), admin_headers).json()  # type: ignore[union-attr]

    assert body["task_id"] == "t-1"
    events = body["events"]
    assert [item["event_type"] for item in events] == ["dispatched", "result"]
    assert events[1]["data"] == {"outcome": "succeeded"}


def test_detail_returns_redacted_params_only(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """详情回的是库里**已脱敏**的参数：调用方拿不到任何原件。

    落库值里 `password` 已被脱敏成占位符；响应只能回这个占位符，
    不能出现明文——因为明文从来就没进过库（`params_redacted_json` 是唯一来源）。
    """
    _insert_task(
        write_db,
        task_id="t-secret",
        created_at=to_rfc3339(utc_now()),
        params={"host": "10.0.0.1", "port": 22, "password": "***"},
    )

    body = _get(center, DETAIL_PATH.format(task_id="t-secret"), admin_headers).json()  # type: ignore[union-attr]

    assert body["params"] == {"host": "10.0.0.1", "port": 22, "password": "***"}
    assert "Authorization" not in body["params"]


def test_detail_survives_a_broken_event_row(
    center: TestClient, admin_headers: dict[str, str], write_db: Callable[..., int]
) -> None:
    """一条坏的 `data_json` 不该让整次审计查询失败——原文放 `raw` 留给排查。"""
    _insert_task(write_db, task_id="t-1", created_at=to_rfc3339(utc_now()))
    write_db(
        "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ("e-bad", "t-1", "progress", None, "{not json", to_rfc3339(utc_now())),
    )

    response = _get(center, DETAIL_PATH.format(task_id="t-1"), admin_headers)

    assert response.status_code == 200  # type: ignore[union-attr]
    event = response.json()["events"][0]  # type: ignore[union-attr]
    assert event["data"] == {"raw": "{not json"}


def test_detail_missing_task_is_not_found(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    response = _get(center, DETAIL_PATH.format(task_id="nope"), admin_headers)

    assert response.status_code == 404  # type: ignore[union-attr]
    body = response.json()  # type: ignore[union-attr]
    assert body["error"]["code"] == "E_NOT_FOUND"
    assert "hint" in body["error"], "404 应给出下一步提示"


def test_response_echoes_request_id(center: TestClient, admin_headers: dict[str, str]) -> None:
    """`05` §六：响应必须回写 `X-Request-ID`。"""
    response = _get(center, TASKS_PATH, admin_headers)

    assert response.headers.get("X-Request-ID")  # type: ignore[union-attr]


def test_request_id_is_propagated(center: TestClient, admin_headers: dict[str, str]) -> None:
    """调用方给的合法 `X-Request-ID` 原样透传（排障按它串联）。"""
    headers = dict(admin_headers)
    # 形态必须是 `req-<26 位 Crockford Base32>`，否则按「未带」处理（`common/request_id.py`）。
    trace_id = "req-01JABCDEFGHJKMNPQRSTVWXYZ0"
    headers["X-Request-ID"] = trace_id

    response = _get(center, TASKS_PATH, headers)

    assert response.headers.get("X-Request-ID") == trace_id  # type: ignore[union-attr]


def test_error_body_request_id_matches_header(
    center: TestClient, admin_headers: dict[str, str]
) -> None:
    """ERR-002：错误对象里的 `request_id` 与响应头一致。"""
    headers = dict(admin_headers)
    trace_id = "req-01JABCDEFGHJKMNPQRSTVWXYZ1"
    headers["X-Request-ID"] = trace_id

    response = _get(center, DETAIL_PATH.format(task_id="nope"), headers)
    body = response.json()  # type: ignore[union-attr]

    assert body["error"]["request_id"] == trace_id
    assert response.headers.get("X-Request-ID") == trace_id  # type: ignore[union-attr]


@pytest.mark.parametrize("limit", ["0", "-1", "201", "99999"])
def test_admin_014_rejects_out_of_range_limit(
    center: TestClient, admin_headers: dict[str, str], limit: str
) -> None:
    """ADMIN-014：`limit=0` 与 `limit>200` **安全报错**，不静默夹边界。"""
    response = _get(center, TASKS_PATH, admin_headers, limit=limit)

    assert response.status_code == 400  # type: ignore[union-attr]
    body = response.json()  # type: ignore[union-attr]
    assert body["error"]["code"] == "E_INVALID_PARAMS"
    assert body["error"]["retryable"] is False
