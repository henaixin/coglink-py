"""P4-01 管理员初始化与解锁 CLI（`08` §四）。

`08` 冻结的约定是 `coglink-center create-admin`（交互输入密码，不接受命令行明文），
本文件只判这条命令与 `coglink-center admin unlock <user>`，不扩到 create-user。
"""

from __future__ import annotations

import io
import sqlite3
import sys
from pathlib import Path

import yaml

from coglink.center.__main__ import main
from coglink.common.config import CenterConfig
from coglink.common.credentials import verify_secret
from coglink.common.db import Database, default_migrations_dir


def _write_config(tmp_path: Path) -> Path:
    config = CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )
    path = tmp_path / "center.yaml"
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _query(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def test_create_admin_is_interactive_and_refuses_second_admin(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("first-password\n"))

    assert main(["create-admin", "--config", str(config_path), "--username", "ops"]) == 0

    rows = _query(tmp_path / "admin.db", "SELECT username, password_hash, role FROM admin_user")
    assert len(rows) == 1
    username, password_hash, role = rows[0]
    assert username == "ops"
    assert role == "admin"
    assert str(password_hash).startswith("$argon2")
    assert verify_secret(str(password_hash), "first-password")

    monkeypatch.setattr(sys, "stdin", io.StringIO("second-password\n"))
    assert main(["create-admin", "--config", str(config_path)]) == 1
    assert _query(tmp_path / "admin.db", "SELECT COUNT(*) FROM admin_user")[0][0] == 1


def test_admin_unlock_clears_login_lock(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)
    database = Database(
        path=tmp_path / "admin.db", migrations_dir=default_migrations_dir("center_admin")
    )
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO admin_login_lock (username, failure_count, window_started_at,"
            " locked_until, last_failed_at) VALUES ('root', 5,"
            " '2026-11-14T00:00:00.000Z', '2099-01-01T00:00:00.000Z',"
            " '2026-11-14T00:00:00.000Z')"
        )
    finally:
        conn.close()

    assert main(["admin", "unlock", "root", "--config", str(config_path)]) == 0
    assert _query(tmp_path / "admin.db", "SELECT COUNT(*) FROM admin_login_lock")[0][0] == 0


def test_create_admin_bad_config_returns_2(tmp_path: Path) -> None:
    assert main(["create-admin", "--config", str(tmp_path / "missing.yaml")]) == 2


def test_create_admin_empty_password_returns_1(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    assert main(["create-admin", "--config", str(config_path)]) == 1


def test_create_admin_duplicate_username_returns_1(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    database = Database(
        path=tmp_path / "admin.db", migrations_dir=default_migrations_dir("center_admin")
    )
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO admin_user (user_id, username, password_hash, role, enabled, created_at)"
            " VALUES ('u-viewer', 'ops', 'x', 'viewer', 1, '2026-11-14T00:00:00.000Z')"
        )
    finally:
        conn.close()
    monkeypatch.setattr(sys, "stdin", io.StringIO("password\n"))
    assert main(["create-admin", "--config", str(config_path), "--username", "ops"]) == 1


def test_admin_unlock_without_lock_is_ok(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)
    assert main(["admin", "unlock", "nobody", "--config", str(config_path)]) == 0


def test_admin_unlock_bad_config_returns_2(tmp_path: Path) -> None:
    assert main(["admin", "unlock", "root", "--config", str(tmp_path / "missing.yaml")]) == 2
