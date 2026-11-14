"""`coglink-center create-user`（R4 补位）。

覆盖：三种角色可建、重复用户名被拒、弱密码被拒、无 tty 行为。
"""

from __future__ import annotations

import io
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

from coglink.center.__main__ import main
from coglink.common.config import CenterConfig
from coglink.common.credentials import verify_secret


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


def _conn(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path, isolation_level=None)


def _rows(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    if not db_path.exists():
        return [(0,)]
    conn = _conn(db_path)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
def test_create_user_all_roles(tmp_path: Path, capsys, role: str, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("StrongPass1!\n"))
    code = main(
        ["create-user", "--config", str(config_path), "--username", f"u_{role}", "--role", role]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"role: {role}" in out or f"role={role}" in out
    assert "user_id" in out
    assert "StrongPass1!" not in out
    rows = _rows(
        tmp_path / "admin.db",
        "SELECT user_id, username, password_hash, role, enabled FROM admin_user WHERE username = ?",
        (f"u_{role}",),
    )
    assert len(rows) == 1
    user_id, username, password_hash, db_role, enabled = rows[0]
    assert username == f"u_{role}"
    assert db_role == role
    assert enabled == 1
    assert verify_secret(str(password_hash), "StrongPass1!")
    assert str(user_id) in out


def test_create_user_duplicate_username_rejected(tmp_path: Path, monkeypatch, capsys) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("StrongPass1!\n"))
    assert (
        main(
            ["create-user", "--config", str(config_path), "--username", "alice", "--role", "viewer"]
        )
        == 0
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("StrongPass2!\n"))
    code = main(
        ["create-user", "--config", str(config_path), "--username", "alice", "--role", "operator"]
    )
    assert code != 0
    err = capsys.readouterr()
    assert "alice" in (err.err + err.out)
    assert (
        _rows(tmp_path / "admin.db", "SELECT COUNT(*) FROM admin_user WHERE username='alice'")[0][0]
        == 1
    )


def test_create_user_weak_password_rejected(tmp_path: Path, monkeypatch, capsys) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("weak\n"))
    code = main(
        ["create-user", "--config", str(config_path), "--username", "bob", "--role", "viewer"]
    )
    assert code != 0
    capsys.readouterr()
    assert (
        _rows(tmp_path / "admin.db", "SELECT COUNT(*) FROM admin_user WHERE username='bob'")[0][0]
        == 0
    )


def test_create_user_non_tty_reads_stdin(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    # default StringIO is not a tty
    monkeypatch.setattr(sys, "stdin", io.StringIO("StrongPass1!\n"))
    assert (
        main(
            ["create-user", "--config", str(config_path), "--username", "carol", "--role", "admin"]
        )
        == 0
    )
    assert (
        _rows(tmp_path / "admin.db", "SELECT COUNT(*) FROM admin_user WHERE username='carol'")[0][0]
        == 1
    )


def test_create_user_password_stdin_flag(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)

    class TtyIn(io.StringIO):
        def isatty(self) -> bool:
            return True

    # even if tty, --password-stdin should read stdin
    monkeypatch.setattr(sys, "stdin", TtyIn("StrongPass1!\n"))
    assert (
        main(
            [
                "create-user",
                "--config",
                str(config_path),
                "--username",
                "dave",
                "--role",
                "viewer",
                "--password-stdin",
            ]
        )
        == 0
    )
    assert (
        _rows(tmp_path / "admin.db", "SELECT COUNT(*) FROM admin_user WHERE username='dave'")[0][0]
        == 1
    )


def test_create_user_writes_cli_audit(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("StrongPass1!\n"))
    assert (
        main(
            [
                "create-user",
                "--config",
                str(config_path),
                "--username",
                "erin",
                "--role",
                "operator",
            ]
        )
        == 0
    )
    rows = _rows(
        tmp_path / "admin.db",
        "SELECT actor_type, action, resource_id, result FROM admin_audit",
    )
    assert len(rows) == 1
    actor_type, action, resource_id, result = rows[0]
    assert actor_type == "system"
    assert action == "create_user"
    assert resource_id == "erin"
    assert result == "ok"
