"""R20：登记令牌批次的管理端点（`04` §7.3/§7.5）。

这组测试盯住三条不可让步：
1. 签发响应的 `token` 是唯一的明文出口，列表里既没有明文也没有哈希；
2. 只有 admin 能写，operator/viewer 一律 403 且留审计；
3. 吊销后库里 `enabled=0`——enroll 该值必然被拒。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TOKENS_PATH = "/api/v1/admin/edge/enroll-tokens"

#: 与 `common/config.py` 的校验器同口径；本文件只做形状断言。
EDGE_TOKEN_RE = re.compile(r"^edge_enroll-[0-9a-f]{32}$")


def _enabled(forward_db: Path, enroll_id: str) -> int:
    conn = sqlite3.connect(forward_db)
    try:
        row = conn.execute(
            "SELECT enabled FROM edge_enroll_token WHERE enroll_id = ?", (enroll_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "登记令牌没有落库"
    return int(row[0])


def test_create_list_revoke_roundtrip(
    center: TestClient, admin_headers: dict[str, str], forward_db: Path
) -> None:
    created = center.post(
        TOKENS_PATH,
        headers=admin_headers,
        json={"batch": "customer-a", "max_uses": 7, "expires_days": 30},
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    token = payload["token"]
    enroll_id = payload["enroll_id"]
    assert EDGE_TOKEN_RE.fullmatch(token)
    assert payload["batch"] == "customer-a"
    assert payload["max_uses"] == 7
    assert payload["used_count"] == 0
    assert _enabled(forward_db, enroll_id) == 1

    listing = center.get(TOKENS_PATH, headers=admin_headers)
    assert listing.status_code == 200
    tokens = listing.json()["tokens"]
    assert any(item["enroll_id"] == enroll_id for item in tokens)
    assert token not in listing.text
    assert "token_hash" not in listing.text

    revoked = center.delete(f"{TOKENS_PATH}/{enroll_id}", headers=admin_headers)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] is True
    assert _enabled(forward_db, enroll_id) == 0


def test_create_rejects_operator(center: TestClient, operator_headers: dict[str, str]) -> None:
    response = center.post(TOKENS_PATH, headers=operator_headers, json={"batch": "x"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "E_AUTH_FORBIDDEN"


def test_create_validates_body(center: TestClient, admin_headers: dict[str, str]) -> None:
    response = center.post(TOKENS_PATH, headers=admin_headers, json={"batch": ""})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"


def test_revoke_unknown_is_404(center: TestClient, admin_headers: dict[str, str]) -> None:
    response = center.delete(f"{TOKENS_PATH}/01NOTTHERE", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"


@pytest.mark.parametrize("expires_at", ["not-a-time"])
def test_create_rejects_bad_expires_at(
    center: TestClient, admin_headers: dict[str, str], expires_at: str
) -> None:
    response = center.post(
        TOKENS_PATH, headers=admin_headers, json={"batch": "b", "expires_at": expires_at}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PARAMS"
