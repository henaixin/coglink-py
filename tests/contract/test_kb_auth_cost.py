"""A3：失败 Bearer 不得按 client principal 数量放大 argon2id 校验。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

KB_CURRENT = "/api/v1/kb/releases/current"


def test_failed_client_bearer_verifies_at_most_one_secret(
    center: TestClient,
    forward_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        for index in range(2):
            conn.execute(
                "INSERT INTO principal (principal_id, role, entity_id, secret_hash, created_at)"
                " VALUES (?, 'client', ?, ?, ?)",
                (
                    new_ulid(),
                    f"client-extra-{index}",
                    "$argon2id$unused",
                    utc_now_rfc3339(),
                ),
            )
    finally:
        conn.close()

    calls: list[str] = []

    def fail_verify(stored_hash: str, candidate: object) -> bool:
        calls.append(stored_hash)
        return False

    monkeypatch.setattr("coglink.center.knowledge.auth.verify_secret", fail_verify)
    response = center.get(KB_CURRENT, headers={"Authorization": "Bearer definitely-wrong"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "E_AUTH_UNAUTHORIZED"
    assert len(calls) <= 1
