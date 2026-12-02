"""R22：客户端管理 API（激活码 / 列表合并状态 / 改名 / 启停 / 删除）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from starlette.testclient import TestClient

from coglink.common.credentials import hash_secret
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

CLIENTS = "/api/v1/admin/clients"


def _create(center: TestClient, headers: dict[str, str], *, name: str = "终端-A") -> dict:
    response = center.post(CLIENTS, headers=headers, json={"name": name, "ttl_hours": 24})
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    assert str(body["code"]).startswith("client_enroll-")
    return body


def _enroll(center: TestClient, code: str) -> dict:
    response = center.post("/api/v1/client/enroll", json={"code": code})
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _find(center: TestClient, headers: dict[str, str], node_id: str) -> dict | None:
    listing = center.get(CLIENTS, headers=headers)
    assert listing.status_code == 200, listing.text
    for item in listing.json()["clients"]:
        if item["node_id"] == node_id:
            return item
    return None


def test_create_enroll_list_update_delete(
    center: TestClient,
    admin_headers: dict[str, str],
    viewer_headers: dict[str, str],
    forward_db: Path,
    knowledge_db: Path,
) -> None:
    forbidden = center.post(CLIENTS, headers=viewer_headers, json={"name": "x"})
    assert forbidden.status_code == 403

    created = _create(center, admin_headers, name="终端-增删改查")
    enrolled = _enroll(center, str(created["code"]))
    node_id = str(enrolled["node_id"])
    token = str(enrolled["client_token"])

    item = _find(center, admin_headers, node_id)
    assert item is not None
    assert item["name"] == "终端-增删改查"
    assert item["enabled"] is True
    assert item["online"] is False
    assert item["has_principal"] is True and item["has_node"] is True

    renamed = center.put(
        f"{CLIENTS}/{node_id}", headers=admin_headers, json={"name": "终端-改名"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["client"]["name"] == "终端-改名"

    disabled = center.put(
        f"{CLIENTS}/{node_id}", headers=admin_headers, json={"enabled": False}
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["client"]["enabled"] is False

    kb_headers = {
        "Authorization": f"Bearer {token}",
        "X-CogLink-Node-Id": node_id,
    }
    blocked = center.get("/api/v1/kb/releases/current", headers=kb_headers)
    assert blocked.status_code == 401

    enabled = center.put(
        f"{CLIENTS}/{node_id}", headers=admin_headers, json={"enabled": True}
    )
    assert enabled.status_code == 200, enabled.text
    allowed = center.get("/api/v1/kb/releases/current", headers=kb_headers)
    assert allowed.status_code == 404  # 通过鉴权，但夹具 knowledge 库还没有发布版本

    deleted = center.delete(f"{CLIENTS}/{node_id}", headers=admin_headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert _find(center, admin_headers, node_id) is None

    revoked = center.get("/api/v1/kb/releases/current", headers=kb_headers)
    assert revoked.status_code == 401

    # 身份与 kb_node 都删掉；提交/同步事件历史保留。
    conn = sqlite3.connect(knowledge_db)
    try:
        row = conn.execute(
            "SELECT node_id FROM kb_node WHERE node_id = ?", (node_id,)
        ).fetchone()
        assert row is None
    finally:
        conn.close()

    # 审计在 admin.db，由上面的真实请求写入；这里只确认 forward 侧没有残留身份。
    conn = sqlite3.connect(forward_db)
    try:
        row = conn.execute(
            "SELECT principal_id FROM principal WHERE role = 'client' AND entity_id = ?",
            (node_id,),
        ).fetchone()
        assert row is None
    finally:
        conn.close()


def test_half_client_can_be_updated_and_config_client_cannot_be_deleted(
    center: TestClient,
    admin_headers: dict[str, str],
    forward_db: Path,
    knowledge_db: Path,
) -> None:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, name, secret_hash,"
            " enabled, created_at) VALUES (?, 'client', ?, ?, ?, 1, ?)",
            (
                new_ulid(),
                "client-half",
                "半残客户端",
                hash_secret("client-half-token"),
                utc_now_rfc3339(),
            ),
        )
    finally:
        conn.close()

    # 只有 principal、没有 kb_node：仍可改名/启停。
    updated = center.put(
        f"{CLIENTS}/client-half", headers=admin_headers, json={"name": "半残-改名"}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["client"]["name"] == "半残-改名"
    assert updated.json()["client"]["has_node"] is False

    # config-client 由 center.yaml 管理，删除必须拒绝。
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO principal (principal_id, role, entity_id, name, secret_hash,"
            " enabled, created_at) VALUES ('config-client', 'client', 'config-client',"
            " 'config-client', ?, 1, ?)",
            (hash_secret("config-token"), utc_now_rfc3339()),
        )
    finally:
        conn.close()
    conn = sqlite3.connect(knowledge_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO kb_node (node_id, name, enabled, created_at)"
            " VALUES ('config-client', 'config-client', 1, ?)",
            (utc_now_rfc3339(),),
        )
    finally:
        conn.close()

    rejected = center.delete(f"{CLIENTS}/config-client", headers=admin_headers)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "E_CONFLICT"
