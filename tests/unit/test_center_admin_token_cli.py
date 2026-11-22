"""P5-R17：`coglink-center create-admin-token`。

判据：明文只打印一次、库里只存哈希与 prefix；`--json` 只输出 token / token_id；
库不存在时明确报错。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from coglink.center.__main__ import main
from coglink.common.credentials import verify_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.time import parse_rfc3339, utc_now


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "center.yaml"
    assert main(["init-config", "--out", str(path), "--public-url", "http://127.0.0.1:8080"]) == 0
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    data = tmp_path / "data"
    raw["storage"].update(
        {
            "admin_db": str(data / "admin.db"),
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
