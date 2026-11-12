"""P2-03：center 重启恢复（`05` §五「center 重启」、`04` §2.1「重启恢复」行）。

口径（规格原文）：

- 在飞任务**统一**标 `E_TASK_UNKNOWN`；
- **不得**标失败后自动重试（`E_TASK_UNKNOWN` 的 `retryable` 恒为 `false`）；
- 这是一次性收敛，不是逐任务判死：不写 `verdict`、不逐条下发取消。

测试不启 app：直接构造「上一进程留下的库 + 新进程的 Watchdog」，模拟重启。
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from coglink.center.forward.registry import ConnectionRegistry
from coglink.center.forward.watchdog import Watchdog
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.time import to_rfc3339, utc_now
from coglink.protocol.errors import RETRYABLE, ErrorCode

CLIENT_ID = "client-lab"
DEVICE_ID = "dev-1"


def _insert_task(forward_db: Path, *, task_id: str, status: str, conn_id: str) -> None:
    now = utc_now()
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO task (task_id, request_id, client_id, device_id, conn_id, action,"
            " params_redacted_json, params_md5, status, created_at, dispatched_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, 'tcp_probe', '{}',"
            " 'd41d8cd98f00b204e9800998ecf8427e', ?, ?, ?, ?)",
            (
                task_id,
                new_request_id(),
                CLIENT_ID,
                DEVICE_ID,
                conn_id,
                status,
                to_rfc3339(now),
                to_rfc3339(now) if status in {"dispatched", "running"} else None,
                to_rfc3339(now + timedelta(minutes=30)),
            ),
        )
    finally:
        conn.close()


def _row(forward_db: Path, task_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(forward_db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM task WHERE task_id = ?", (task_id,)).fetchone()
        assert row is not None
        return cast(sqlite3.Row, row)
    finally:
        conn.close()


def _events(forward_db: Path, task_id: str) -> list[str]:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT event_type FROM task_event WHERE task_id = ? ORDER BY rowid",
                (task_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _watchdog(forward_db: Path) -> tuple[Watchdog, SingleWriter]:
    database = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    writer = SingleWriter(database, name="p2-03-restart")
    return Watchdog(writer, ConnectionRegistry()), writer


async def test_task_012_restart_turns_inflight_tasks_into_unknown(forward_db: Path) -> None:
    """TASK-012：重启把 `pending` / `dispatched` / `running` 三类在飞任务统一转 unknown。"""
    pending = new_task_id()
    dispatched = new_task_id()
    running = new_task_id()
    _insert_task(forward_db, task_id=pending, status="pending", conn_id=new_conn_id())
    _insert_task(forward_db, task_id=dispatched, status="dispatched", conn_id=new_conn_id())
    _insert_task(forward_db, task_id=running, status="running", conn_id=new_conn_id())

    watchdog, writer = _watchdog(forward_db)
    await writer.start()
    try:
        recovered = await watchdog.recover_after_restart()
    finally:
        await writer.close()

    assert set(recovered) == {pending, dispatched, running}
    for task_id in (pending, dispatched, running):
        row = _row(forward_db, task_id)
        assert row["status"] == "timeout_unknown", "重启只认 unknown，不标 failed"
        assert row["outcome"] == "unknown"
        assert row["error_code"] == "E_TASK_UNKNOWN"
        assert row["finished_at"] is not None
        assert RETRYABLE[ErrorCode(str(row["error_code"]))] is False, "不得自动重试"


async def test_task_012_restart_does_not_touch_terminal_tasks(forward_db: Path) -> None:
    """终态任务不被重启改写：`succeeded` / `failed` / `cancelled` 原样留着。"""
    succeeded = new_task_id()
    failed = new_task_id()
    cancelled = new_task_id()
    for task_id, status in (
        (succeeded, "succeeded"),
        (failed, "failed"),
        (cancelled, "cancelled"),
    ):
        _insert_task(forward_db, task_id=task_id, status=status, conn_id=new_conn_id())

    watchdog, writer = _watchdog(forward_db)
    await writer.start()
    try:
        recovered = await watchdog.recover_after_restart()
    finally:
        await writer.close()

    assert recovered == []
    assert _row(forward_db, succeeded)["status"] == "succeeded"
    assert _row(forward_db, failed)["status"] == "failed"
    assert _row(forward_db, cancelled)["status"] == "cancelled"


async def test_task_012_restart_is_idempotent(forward_db: Path) -> None:
    """重启收敛只发生一次：第二次启动没有在飞任务，不重复写事件。"""
    task_id = new_task_id()
    _insert_task(forward_db, task_id=task_id, status="dispatched", conn_id=new_conn_id())

    watchdog, writer = _watchdog(forward_db)
    await writer.start()
    try:
        first = await watchdog.recover_after_restart()
        second = await watchdog.recover_after_restart()
    finally:
        await writer.close()

    assert first == [task_id]
    assert second == []
    assert _events(forward_db, task_id).count("restart_unknown") == 1


async def test_task_012_restart_writes_no_verdict_and_no_cancel(forward_db: Path) -> None:
    """重启恢复不是判死：不写 `verdict` / `watchdog_audit`，也不逐条下发取消。

    取消只在 watchdog 逐条判死时下发（§5 第 2 条）；重启是一次性收敛，走另一条事件名，
    这样事后再看审计能分清「重启被收敛」和「被 watchdog 判死」。
    """
    task_id = new_task_id()
    conn_id = new_conn_id()
    _insert_task(forward_db, task_id=task_id, status="running", conn_id=conn_id)

    watchdog, writer = _watchdog(forward_db)
    await writer.start()
    try:
        await watchdog.recover_after_restart()
    finally:
        await writer.close()

    events = _events(forward_db, task_id)
    assert "restart_unknown" in events
    assert "verdict" not in events
    assert "watchdog_audit" not in events


async def test_task_012_restart_leaves_rows_for_audit(forward_db: Path) -> None:
    """行必须留着：管理页面要能看到「命令可能已执行」（`04` §2.2 安全规则 2）。"""
    task_id = new_task_id()
    _insert_task(forward_db, task_id=task_id, status="dispatched", conn_id=new_conn_id())

    watchdog, writer = _watchdog(forward_db)
    await writer.start()
    try:
        await watchdog.recover_after_restart()
    finally:
        await writer.close()

    row = _row(forward_db, task_id)
    assert row["status"] == "timeout_unknown"
    assert row["params_md5"] == "d41d8cd98f00b204e9800998ecf8427e", "参数摘要留着供核对"


@pytest.mark.parametrize("status", ["pending", "dispatched", "running"])
async def test_task_012_every_inflight_status_is_covered(forward_db: Path, status: str) -> None:
    """三态逐一验证（防止 `IN (...)` 只写了两个）。"""
    task_id = new_task_id()
    _insert_task(forward_db, task_id=task_id, status=status, conn_id=new_conn_id())

    watchdog, writer = _watchdog(forward_db)
    await writer.start()
    try:
        assert await watchdog.recover_after_restart() == [task_id]
    finally:
        await writer.close()

    assert _row(forward_db, task_id)["status"] == "timeout_unknown"
