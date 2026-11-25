"""Pre-production audit regressions for center CLI safety defaults."""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import sys
from pathlib import Path

import yaml

from coglink.center.__main__ import main
from coglink.common.config import CenterConfig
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


def _row_count(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def test_create_admin_rejects_short_password(tmp_path: Path, monkeypatch) -> None:
    config_path = _write_config(tmp_path)
    Database(
        path=tmp_path / "admin.db",
        migrations_dir=default_migrations_dir("center_admin"),
    ).migrate()
    monkeypatch.setattr(sys, "stdin", io.StringIO("short\n"))

    assert main(["create-admin", "--config", str(config_path)]) == 1
    assert _row_count(tmp_path / "admin.db", "admin_user") == 0


def test_init_config_writes_0600_under_umask_022(tmp_path: Path) -> None:
    path = tmp_path / "center.yaml"
    previous = os.umask(0o022)
    try:
        assert main(["init-config", "--out", str(path), "--public-url", "https://center.test"]) == 0
    finally:
        os.umask(previous)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
