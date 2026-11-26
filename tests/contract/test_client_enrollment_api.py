"""R21：`POST /api/v1/client/enroll` 一次性兑换契约。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.credentials import hash_secret, verify_secret
from coglink.common.db import SingleWriter
from coglink.common.ids import new_ulid
from coglink.common.time import to_rfc3339, utc_now, utc_now_rfc3339
from coglink.protocol.routes import CLIENT_ENROLL_PATH, HTTP_ROUTES, HttpMethod, Route


def _insert_enrollment(
    forward_db: Path,
    *,
    code: str,
    name: str = "客户端 A",
    expires_at: str | None = None,
    used_at: str | None = None,
    used_node_id: str | None = None,
) -> str:
    enroll_id = new_ulid()
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO client_enroll_token"
            " (enroll_id, name, token_hash, created_at, expires_at, used_at, used_node_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                enroll_id,
                name,
                hash_secret(code),
                utc_now_rfc3339(),
                expires_at or to_rfc3339(utc_now() + timedelta(hours=1)),
                used_at,
                used_node_id,
            ),
        )
    finally:
        conn.close()
    return enroll_id


def _enrollment_row(forward_db: Path, enroll_id: str) -> tuple[object, ...]:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        row = conn.execute(
            "SELECT name, token_hash, used_at, used_node_id"
            " FROM client_enroll_token WHERE enroll_id = ?",
            (enroll_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return tuple(row)


def test_route_is_frozen_and_mounted(center: TestClient) -> None:
    assert Route(HttpMethod.POST, CLIENT_ENROLL_PATH) in HTTP_ROUTES
    response = center.post(CLIENT_ENROLL_PATH, json={})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_successful_exchange_creates_matching_identity_and_kb_node(
    center: TestClient,
    forward_db: Path,
    knowledge_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    code = f"client_enroll-{'b' * 32}"
    enroll_id = _insert_enrollment(forward_db, code=code, name="门店 A")

    response = center.post(
        CLIENT_ENROLL_PATH,
        json={"code": code, "client_version": "1.4.1"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"node_id", "client_token", "name"}
    assert body["name"] == "门店 A"
    node_id = str(body["node_id"])
    client_token = str(body["client_token"])
    assert node_id
    assert client_token
    assert code not in response.text
    assert response.headers["X-Request-ID"]

    principals = query_db(
        forward_db,
        "SELECT entity_id, name, secret_hash, client_version, enabled"
        " FROM principal WHERE role = 'client' AND entity_id = ?",
        (node_id,),
    )
    assert len(principals) == 1
    entity_id, name, secret_hash, client_version, enabled = principals[0]
    assert (entity_id, name, client_version, enabled) == (node_id, "门店 A", "1.4.1", 1)
    secret_hash = str(secret_hash)
    assert secret_hash != client_token
    assert verify_secret(secret_hash, client_token) is True

    nodes = query_db(knowledge_db, "SELECT node_id, name, enabled FROM kb_node")
    assert nodes == [(node_id, "门店 A", 1)]

    row = _enrollment_row(forward_db, enroll_id)
    assert row[0] == "门店 A"
    assert row[1] != code
    assert verify_secret(str(row[1]), code) is True
    assert row[2] is not None
    assert row[3] == node_id

    authenticated = center.get(
        f"/api/v1/kb/nodes/{node_id}/status",
        headers={"Authorization": f"Bearer {client_token}"},
    )
    assert authenticated.status_code == 200, authenticated.text
    assert authenticated.json()["node_id"] == node_id


def test_duplicate_exchange_is_rejected_without_second_identity(
    center: TestClient,
    forward_db: Path,
    knowledge_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    code = f"client_enroll-{'c' * 32}"
    _insert_enrollment(forward_db, code=code)

    first = center.post(CLIENT_ENROLL_PATH, json={"code": code})
    assert first.status_code == 201, first.text
    node_id = str(first.json()["node_id"])
    duplicate = center.post(CLIENT_ENROLL_PATH, json={"code": code})
    assert duplicate.status_code == 401, duplicate.text
    assert duplicate.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"

    assert query_db(
        forward_db,
        "SELECT COUNT(*) FROM principal WHERE role = 'client' AND entity_id = ?",
        (node_id,),
    ) == [(1,)]
    assert query_db(knowledge_db, "SELECT COUNT(*) FROM kb_node") == [(1,)]


def test_expired_code_is_rejected(
    center: TestClient,
    forward_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
) -> None:
    code = f"client_enroll-{'d' * 32}"
    _insert_enrollment(
        forward_db,
        code=code,
        expires_at=to_rfc3339(utc_now() - timedelta(seconds=1)),
    )

    response = center.post(CLIENT_ENROLL_PATH, json={"code": code})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"
    assert query_db(
        forward_db,
        "SELECT COUNT(*) FROM principal WHERE role = 'client' AND name = '客户端 A'",
    ) == [(0,)]


@pytest.mark.parametrize(
    "code",
    [
        "",
        "not-a-code",
        "client_enroll-" + "A" * 32,
        "client_enroll-" + "a" * 31,
        "edge_enroll-" + "a" * 32,
    ],
)
def test_invalid_code_format_is_invalid_params(center: TestClient, code: str) -> None:
    response = center.post(CLIENT_ENROLL_PATH, json={"code": code})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"
    if code:
        assert code not in response.text


def test_knowledge_failure_compensates_forward_identity_and_used_marker(
    center: TestClient,
    forward_db: Path,
    knowledge_db: Path,
    query_db: Callable[..., list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = f"client_enroll-{'e' * 32}"
    enroll_id = _insert_enrollment(forward_db, code=code)
    original = SingleWriter.transaction

    async def fail_knowledge(
        self: SingleWriter,
        work: Callable[[sqlite3.Connection], object],
        *,
        before_commit: Callable[[object], object] | None = None,
    ) -> object:
        if self.name == "center-knowledge":
            raise sqlite3.OperationalError("knowledge unavailable")
        return await original(self, work, before_commit=before_commit)  # type: ignore[arg-type]

    monkeypatch.setattr(SingleWriter, "transaction", fail_knowledge)

    response = center.post(CLIENT_ENROLL_PATH, json={"code": code})
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "E_INTERNAL"
    assert code not in response.text

    assert query_db(
        forward_db,
        "SELECT COUNT(*) FROM principal WHERE role = 'client' AND name = '客户端 A'",
    ) == [(0,)]
    assert query_db(knowledge_db, "SELECT COUNT(*) FROM kb_node") == [(0,)]
    row = _enrollment_row(forward_db, enroll_id)
    assert row[2] is None
    assert row[3] is None
