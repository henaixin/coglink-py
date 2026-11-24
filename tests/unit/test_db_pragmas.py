"""SQLite 连接级 PRAGMA 回归。"""

from __future__ import annotations

from pathlib import Path

from coglink.common.db import Database


def test_temp_store_memory_supports_large_batch_update(tmp_path: Path) -> None:
    """temp_store=MEMORY 时，200 行批量 UPDATE 不依赖 /var/tmp 临时文件。"""
    db = Database(path=tmp_path / "db.sqlite", migrations_dir=tmp_path / "migrations")
    conn = db.connect()
    try:
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2

        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)")
        conn.executemany(
            "INSERT INTO t (id, value) VALUES (?, ?)",
            [(index, index) for index in range(200)],
        )

        placeholders = ", ".join("?" for _ in range(200))
        conn.execute("BEGIN IMMEDIATE")
        try:
            rowcount = conn.execute(
                f"UPDATE t SET value = value + 1 WHERE id IN ({placeholders})",
                list(range(200)),
            ).rowcount
        finally:
            conn.execute("ROLLBACK")

        assert rowcount == 200
    finally:
        conn.close()
