"""P4-06：操作审计查询（`specs/R4-P4.md` ADMIN-013、SEC-002、注 10）。

判据：

- ADMIN-013：返回操作者、`request_id`、目标、结果完整；
- 角色：`04` §7.4 只给 admin「完整敏感审计」；operator/viewer 访问一律 403，
  且 403 由 `AdminGate` 落审计；
- 注 10：**按值脱敏**——`detail_json` 里的 `Bearer …`、`token=`、`password=`
  即使键名无害也必须抹掉；
- 审计查询自身必须落审计；
- 分页边界沿用 ADMIN-014：`limit=0`、`limit>200`、坏 cursor 均 400。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

AUDIT_PATH = "/api/v1/admin/audit"
CANCEL_PATH = "/api/v1/admin/tasks/{task_id}/cancel"
KB = "/api/v1/admin/kb"

_INSERT_TASK = """
INSERT INTO task (
  task_id, request_id, client_id, device_id, conn_id, action,
  params_redacted_json, params_md5, status, outcome, error_code, error_json,
  exit_code, duration_ms, cancel_requested_at, created_at, dispatched_at,
  started_at, last_progress_at, expires_at, finished_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_LEAKS = (
    "Bearer leaked-bearer-value",
    "token=leaked-token-value",
    "password=leaked-password-value",
)


def _insert_task(forward_db: Path, *, task_id: str) -> None:
    now = utc_now_rfc3339()
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            _INSERT_TASK,
            (
                task_id,
                f"req-{task_id}",
                "client-lab",
                "dev-1",
                "conn-0001",
                "tcp_probe",
                json.dumps({"host": "10.0.0.1", "port": 443}),
                "0" * 32,
                "dispatched",
                None,
                None,
                None,
                None,
                None,
                None,
                now,
                now,
                now,
                now,
                now,
                None,
            ),
        )
    finally:
        conn.close()


def _insert_raw_audit(
    admin_db: Path,
    *,
    action: str = "admin.leaky",
    resource_id: str = "target-1",
    request_id: str = "req-leaky",
    ip: str = "203.0.113.9",
    result: str = "ok",
    detail: dict[str, object] | None = None,
    created_at: str | None = None,
) -> str:
    """直接写一行含内联凭据的审计：模拟「旧行 / 其他写入点」留下的敏感文本。"""
    audit_id = new_ulid()
    payload = detail or {
        "reason": "leaky reason",
        "target": resource_id,
        "source_ip": ip,
        "request_id": request_id,
        "note": " | ".join(_LEAKS),
    }
    conn = sqlite3.connect(admin_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO admin_audit (audit_id, actor_type, actor_id, action, resource_type,"
            " resource_id, request_id, ip, result, error_code, detail_json, created_at)"
            " VALUES (?, 'token', 'actor-1', ?, 'kb_release', ?, ?, ?, ?, NULL, ?, ?)",
            (
                audit_id,
                action,
                resource_id,
                request_id,
                ip,
                result,
                json.dumps(payload, ensure_ascii=False),
                created_at if created_at is not None else utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()
    return audit_id


def _audits(payload: object) -> list[dict[str, object]]:
    assert isinstance(payload, dict)
    items = payload["audits"]
    assert isinstance(items, list)
    return [item for item in items if isinstance(item, dict)]


# ------------------------------------------------------------------ ADMIN-013


def test_admin_013_audit_query_has_operator_target_result(
    center: TestClient,
    operator_headers: dict[str, str],
    admin_headers: dict[str, str],
    forward_db: Path,
) -> None:
    """操作者、request_id、目标、结果、来源 IP、时间与 reason 全部可读。"""
    _insert_task(forward_db, task_id="t-audit-query")
    trace = "req-01JABCDEFGHJKMNPQRSTVWXYZ3"
    cancelled = center.post(
        CANCEL_PATH.format(task_id="t-audit-query"),
        headers={**operator_headers, "X-Request-ID": trace},
        json={"reason": "审计查询用例"},
    )
    assert cancelled.status_code == 200, cancelled.text

    response = center.get(AUDIT_PATH, headers=admin_headers, params={"action": "admin.task.cancel"})
    assert response.status_code == 200, response.text
    items = _audits(response.json())
    assert len(items) == 1
    item = items[0]

    assert item["actor_type"] == "token"
    assert item["actor_id"]
    assert item["request_id"] == trace
    assert item["target"] == "t-audit-query"
    assert item["resource_id"] == "t-audit-query"
    assert item["result"] == "ok"
    assert item["source_ip"] in ("testclient", "127.0.0.1")
    assert item["created_at"]
    assert item["reason"] == "审计查询用例"
    assert item["detail"]["reason"] == "审计查询用例"
    assert item["detail"]["request_id"] == trace


# ------------------------------------------------------- 角色：完整 vs 脱敏


def test_admin_gets_full_sensitive_audit_but_values_are_still_masked(
    center: TestClient,
    admin_headers: dict[str, str],
    admin_db: Path,
) -> None:
    """admin 能看完整结构；注 10 的按值脱敏对 admin 同样生效，不因角色放宽。"""
    _insert_raw_audit(admin_db)

    response = center.get(AUDIT_PATH, headers=admin_headers, params={"action": "admin.leaky"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sensitive"] is True
    item = _audits(body)[0]

    assert item["source_ip"] == "203.0.113.9"
    assert item["actor_id"] == "actor-1"
    assert item["detail"]["note"].count("******") == 3
    text = json.dumps(body, ensure_ascii=False)
    for leaked in ("leaked-bearer-value", "leaked-token-value", "leaked-password-value"):
        assert leaked not in text
    assert "Bearer ******" in str(item["detail"]["note"])


def test_operator_and_viewer_are_forbidden(
    center: TestClient,
    operator_headers: dict[str, str],
    viewer_headers: dict[str, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    """M-7/M-9：非 admin 访问审计查询 → 403，且 403 自身落审计。"""
    for headers in (operator_headers, viewer_headers):
        response = center.get(AUDIT_PATH, headers=headers, params={"action": "admin.leaky"})
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"

    rows = query_db(
        admin_db,
        "SELECT result, error_code FROM admin_audit"
        " WHERE action = 'admin.audit.query' AND error_code = 'E_AUTH_FORBIDDEN'",
    )
    assert len(rows) == 2, rows
    assert all(result == "error" for result, _ in rows)


# ------------------------------------------------------- 审计查询自身留痕


def test_audit_query_writes_its_own_audit(
    center: TestClient,
    admin_headers: dict[str, str],
    admin_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    trace = "req-01JABCDEFGHJKMNPQRSTVWXYZ4"
    response = center.get(AUDIT_PATH, headers={**admin_headers, "X-Request-ID": trace})
    assert response.status_code == 200, response.text

    rows = query_db(
        admin_db,
        "SELECT actor_id, request_id, result, resource_type, detail_json"
        " FROM admin_audit WHERE action = 'admin.audit.query'",
    )
    assert len(rows) == 1, rows
    actor_id, request_id, result, resource_type, detail_json = rows[0]
    assert actor_id
    assert request_id == trace
    assert result == "ok"
    assert resource_type == "admin_audit"
    detail = json.loads(str(detail_json))
    assert detail["reason"] == "audit_query"
    assert detail["request_id"] == trace


# ----------------------------------------------------------- 未认证与分页


def test_audit_query_requires_authentication(center: TestClient) -> None:
    response = center.get(AUDIT_PATH)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"


def test_audit_query_pagination_edges(center: TestClient, admin_headers: dict[str, str]) -> None:
    for params in ({"limit": "0"}, {"limit": "201"}, {"cursor": "not-base64!!!"}):
        response = center.get(AUDIT_PATH, headers=admin_headers, params=params)
        assert response.status_code == 400, (params, response.text)
        assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


@pytest.mark.parametrize(
    "params",
    [
        {"result": "nope"},
        {"action": ""},
        {"actor_id": ""},
        {"since": "not-a-time"},
        {"until": "not-a-time"},
    ],
)
def test_audit_query_rejects_bad_filters(
    center: TestClient, admin_headers: dict[str, str], params: dict[str, str]
) -> None:
    response = center.get(AUDIT_PATH, headers=admin_headers, params=params)
    assert response.status_code == 400, (params, response.text)
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_audit_query_accepts_all_filters(
    center: TestClient, admin_headers: dict[str, str], admin_db: Path
) -> None:
    first = _insert_raw_audit(admin_db, action="admin.alpha", resource_id="a")
    second = _insert_raw_audit(admin_db, action="admin.beta", resource_id="b")

    response = center.get(
        AUDIT_PATH,
        headers=admin_headers,
        params={
            "result": "ok",
            "actor_id": "actor-1",
            "since": "2000-01-01T00:00:00.000Z",
            "until": "2100-01-01T00:00:00.000Z",
            "limit": "200",
        },
    )
    assert response.status_code == 200, response.text
    ids = {item["audit_id"] for item in _audits(response.json())}
    assert {first, second} <= ids


def test_audit_query_tolerates_broken_detail_json(
    center: TestClient, admin_headers: dict[str, str], admin_db: Path
) -> None:
    """历史坏行不应把整个查询打成 500：detail 退化成空对象。"""
    for index, raw in enumerate(("not-json", "[1, 2]")):
        conn = sqlite3.connect(admin_db, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO admin_audit (audit_id, actor_type, actor_id, action,"
                " resource_type, resource_id, request_id, ip, result, error_code,"
                " detail_json, created_at) VALUES (?, 'token', 'actor-1', 'admin.broken',"
                " 'kb_release', 'r', 'req-broken', '203.0.113.9', 'ok', NULL, ?, ?)",
                (new_ulid() + str(index), raw, utc_now_rfc3339()),
            )
        finally:
            conn.close()

    response = center.get(AUDIT_PATH, headers=admin_headers, params={"action": "admin.broken"})
    assert response.status_code == 200, response.text
    items = _audits(response.json())
    assert len(items) == 2
    assert all(item["detail"] == {} for item in items)
    assert all(item["reason"] is None for item in items)


def test_audit_query_filters_and_cursor(
    center: TestClient,
    admin_headers: dict[str, str],
    admin_db: Path,
) -> None:
    # The query is created_at DESC, so give the first-inserted row the newer
    # timestamp; then page 1 is `first` and the cursor's second page is `second`.
    first = _insert_raw_audit(
        admin_db,
        action="admin.alpha",
        resource_id="a",
        created_at="2099-01-01T00:00:01.000Z",
    )
    second = _insert_raw_audit(
        admin_db,
        action="admin.beta",
        resource_id="b",
        created_at="2099-01-01T00:00:00.000Z",
    )

    alpha = center.get(AUDIT_PATH, headers=admin_headers, params={"action": "admin.alpha"})
    assert [item["audit_id"] for item in _audits(alpha.json())] == [first]

    page = center.get(AUDIT_PATH, headers=admin_headers, params={"limit": "1"})
    assert page.status_code == 200, page.text
    body = page.json()
    assert len(_audits(body)) == 1
    cursor = body["next_cursor"]
    assert cursor

    following = center.get(
        AUDIT_PATH, headers=admin_headers, params={"limit": "1", "cursor": cursor}
    )
    assert following.status_code == 200, following.text
    assert _audits(following.json())[0]["audit_id"] == second


# ------------------------------------------------------------------ SEC-002


def test_sec_002_audit_never_contains_knowledge_body(
    center: TestClient,
    admin_headers: dict[str, str],
    operator_headers: dict[str, str],
) -> None:
    """审核提交会写审计，但正文只留在 `kb_blob`，审计查询响应里不得出现。"""
    body_secret = "SUBMISSION-BODY-SECRET-9f3c"
    created = center.put(
        f"{KB}/draft/files/docs/base.md",
        headers=admin_headers,
        json={"content": "# base\n", "expected_revision": 1},
    )
    assert created.status_code == 200, created.text
    published = center.post(f"{KB}/releases", headers=admin_headers, json={"summary": "bootstrap"})
    assert published.status_code == 201, published.text

    node = center.post(f"{KB}/nodes", headers=admin_headers, json={"name": "audit-node"})
    assert node.status_code == 201, node.text
    node_body = node.json()
    submission = center.post(
        "/api/v1/kb/submissions",
        headers={"Authorization": f"Bearer {node_body['client_token']}"},
        json={
            "node_id": node_body["node_id"],
            "base_version": "V1.0",
            "summary": "含正文的提交",
            "changes": [{"path": "docs/secret.md", "action": "add", "content": body_secret}],
        },
    )
    assert submission.status_code == 201, submission.text
    submission_id = submission.json()["submission_id"]

    reviewed = center.post(
        f"{KB}/submissions/{submission_id}/review",
        headers=operator_headers,
        json={"status": "accepted", "comment": "看过了"},
    )
    assert reviewed.status_code == 200, reviewed.text

    response = center.get(AUDIT_PATH, headers=admin_headers, params={"limit": "200"})
    assert response.status_code == 200, response.text
    assert body_secret not in response.text
    assert submission_id in response.text
