"""本地同步状态（`kb_sync_state`，`11` §3.4）。

这张表是「最近一次成功同步」的**本地**记录，`kb_status` 与 `sync_status` 都只读它，
不联网。`sync_download` 在原子切换成功后写；`pending_report` 表示 applied 上报还没成功，
由下一次 `sync_download` 入口补报（`specs/R3-P3.md` §2 注 6）。

写入会按需迁移 `index.db`：`sync_download` 可能是进程里第一个创建知识库库的动作。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from coglink.common.db import Database, default_migrations_dir

__all__ = ["SyncState", "read_sync_state", "set_pending_report", "write_sync_state"]


@dataclass(frozen=True, slots=True)
class SyncState:
    mirror_version: str | None
    manifest_md5: str | None
    negative_checked_at: str | None
    pending_report: bool


def _database(state_dir: str | Path) -> Database:
    return Database(
        path=Path(state_dir) / "index.db",
        migrations_dir=default_migrations_dir("client_knowledge"),
    )


def read_sync_state(state_dir: str | Path) -> SyncState | None:
    """读取 `kb_sync_state(id=1)`；库不存在、无行或读失败都返回 `None`。"""
    path = Path(state_dir) / "index.db"
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT mirror_version, manifest_md5, negative_checked_at, pending_report"
            " FROM kb_sync_state WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return SyncState(
        mirror_version=row[0],
        manifest_md5=row[1],
        negative_checked_at=row[2],
        pending_report=bool(row[3]),
    )


def write_sync_state(
    state_dir: str | Path,
    *,
    mirror_version: str | None,
    manifest_md5: str | None = None,
    negative_checked_at: str | None = None,
    pending_report: bool = False,
) -> None:
    """整行覆盖写入；调用方负责把未变化的字段带上。"""
    database = _database(state_dir)
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO kb_sync_state(id, mirror_version, manifest_md5,"
            " negative_checked_at, pending_report) VALUES (1, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " mirror_version = excluded.mirror_version,"
            " manifest_md5 = excluded.manifest_md5,"
            " negative_checked_at = excluded.negative_checked_at,"
            " pending_report = excluded.pending_report",
            (mirror_version, manifest_md5, negative_checked_at, 1 if pending_report else 0),
        )
        conn.commit()
    finally:
        conn.close()


def set_pending_report(state_dir: str | Path, pending: bool) -> None:
    """只改 `pending_report`，其余字段原样保留。"""
    current = read_sync_state(state_dir)
    if current is None:
        return
    write_sync_state(
        state_dir,
        mirror_version=current.mirror_version,
        manifest_md5=current.manifest_md5,
        negative_checked_at=current.negative_checked_at,
        pending_report=pending,
    )
