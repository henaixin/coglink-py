"""P5-R17：`coglink-center create-admin-token`。

判据：明文只打印一次、库里只存哈希与 prefix；`--json` 只输出 token / token_id；
库不存在时明确报错。
"""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from coglink.center.__main__ import main
from coglink.common.credentials import verify_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.time import parse_rfc3339, utc_now


def _write_config(tmp_path: Path, *, admin_db: Path | None = None) -> Path:
    path = tmp_path / "center.yaml"
    assert main(["init-config", "--out", str(path), "--public-url", "http://127.0.0.1:8080"]) == 0
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    data = tmp_path / "data"
    raw["storage"].update(
        {
            "admin_db": str(admin_db or data / "admin.db"),
            "forward_db": str(data / "forward.db"),
            "knowledge_db": str(data / "knowledge.db"),
            "blob_dir": str(data / "blobs"),
        }
    )
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return path


def _migrate_admin(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "admin.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    Database(path=path, migrations_dir=default_migrations_dir("center_admin")).migrate()
    return path


def _rows(path: Path, sql: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_create_admin_token_writes_verifiable_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(tmp_path)
    admin_db = _migrate_admin(tmp_path)
    capsys.readouterr()

    assert (
        main(
            [
                "create-admin-token",
                "--config",
                str(config),
                "--role",
                "operator",
                "--expires-days",
                "7",
                "--json",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    payload = json.loads(out)
    token = payload["token"]
    assert set(payload) == {"token", "token_id"}
    assert len(token) == 43
    assert out.count(token) == 1

    rows = _rows(admin_db, "SELECT * FROM admin_token")
    assert len(rows) == 1
    row = rows[0]
    assert row["token_id"] == payload["token_id"]
    assert row["role"] == "operator"
    assert row["enabled"] == 1
    assert row["prefix"] == token[:8]
    assert verify_secret(row["token_hash"], token) is True
    assert row["expires_at"] is not None
    assert parse_rfc3339(row["expires_at"]) > utc_now()


def test_create_admin_token_requires_existing_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(tmp_path)
    capsys.readouterr()

    assert main(["create-admin-token", "--config", str(config), "--json"]) == 2
    captured = capsys.readouterr()
    assert "数据库不存在" in captured.err
    assert captured.out == ""


def test_preset_admin_token_hash_and_bearer_auth(
    tmp_path: Path,
    admin_db: Path,
    https_center: TestClient,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _write_config(tmp_path, admin_db=admin_db)
    capsys.readouterr()
    token = secrets.token_hex(32)
    args = ["create-admin-token", "--config", str(config), "--from-stdin", "--json"]
    query = "SELECT * FROM admin_token WHERE name = 'admin-install-preset'"

    monkeypatch.setattr("sys.stdin", io.StringIO(token))
    assert main(args) == 0
    issued = capsys.readouterr()
    (row,) = _rows(admin_db, query)
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert json.loads(issued.out) == {"token_id": row["token_id"]}
    assert token not in issued.out + issued.err
    assert https_center.get(
        "/api/v1/admin/clients", headers={"Authorization": f"Bearer {token}"}
    ).status_code == 200
    wrong_token = token[:8] + secrets.token_hex(32)
    assert https_center.get(
        "/api/v1/admin/clients", headers={"Authorization": f"Bearer {wrong_token}"}
    ).status_code == 401

    # Bearer 认证会更新 last_used_at，重跑安装不能改变其余字段或生成新记录。
    before_retry = _rows(admin_db, query)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{token}\n"))
    assert main(args) == 0
    assert capsys.readouterr().out == issued.out
    monkeypatch.setattr("sys.stdin", io.StringIO(wrong_token))
    assert main(args) == 1
    conflict = capsys.readouterr()
    assert "冲突" in conflict.err
    assert wrong_token not in conflict.out + conflict.err
    assert _rows(admin_db, query) == before_retry

    with closing(sqlite3.connect(admin_db, isolation_level=None)) as conn:
        conn.execute(
            "UPDATE admin_token SET expires_at = ? WHERE token_id = ?",
            ("2020-01-01T00:00:00.000Z", row["token_id"]),
        )
    expired = _rows(admin_db, query)
    monkeypatch.setattr("sys.stdin", io.StringIO(token))
    assert main(args) == 1
    rejected = capsys.readouterr()
    assert "不可用" in rejected.err
    assert token not in rejected.out + rejected.err
    assert _rows(admin_db, query) == expired
