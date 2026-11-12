"""P2-03：watchdog 的召回、复核、四步判死（`04` §2.1、`06` S4/S5/S6、`10` §四）。

不启 app：直接驱动 `Watchdog` + 真实 `SingleWriter` + 真实 SQLite，时间由测试传入
（`now=`），不 sleep、不等真实定时器。这样判据是「哪个时刻判死」而不是「等了多久」。
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from fastapi import WebSocket

from coglink.center.forward.registry import ConnectionRegistry, Session
from coglink.center.forward.watchdog import (
    INFLIGHT_STATUSES,
    REVIEW_WINDOW,
    WATCHDOG_INTERVAL_SECONDS,
    Watchdog,
)
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.common.time import to_rfc3339, utc_now
from coglink.protocol.errors import RETRYABLE, ErrorCode

CLIENT_ID = "client-lab"
DEVICE_ID = "dev-1"


# ----------------------------------------------------------------- 造数据


def _insert_task(
    forward_db: Path,
    *,
    task_id: str,
    status: str = "dispatched",
    conn_id: str | None = None,
    last_progress_at: str | None = None,
    dispatched_at: str | None = None,
    created_at: str | None = None,
) -> str:
    """直接落一行在飞任务（绕过状态机，只造 watchdog 要看的形状）。"""
    now = utc_now()
    resolved_conn = conn_id or new_conn_id()
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO task (task_id, request_id, client_id, device_id, conn_id, action,"
            " params_redacted_json, params_md5, status, created_at, dispatched_at,"
            " last_progress_at, expires_at) VALUES (?, ?, ?, ?, ?, 'tcp_probe', '{}',"
            " 'd41d8cd98f00b204e9800998ecf8427e', ?, ?, ?, ?, ?)",
            (
                task_id,
                new_request_id(),
                CLIENT_ID,
                DEVICE_ID,
                resolved_conn,
                status,
                created_at or to_rfc3339(now),
                dispatched_at,
                last_progress_at,
                to_rfc3339(now + timedelta(minutes=30)),
            ),
        )
    finally:
        conn.close()
    return resolved_conn


def _row(forward_db: Path, task_id: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(forward_db)
    conn.row_factory = sqlite3.Row
    try:
        return cast(
            sqlite3.Row | None,
            conn.execute("SELECT * FROM task WHERE task_id = ?", (task_id,)).fetchone(),
        )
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


def _watchdog(
    forward_db: Path, *, registry: ConnectionRegistry | None = None
) -> tuple[Watchdog, SingleWriter, ConnectionRegistry]:
    database = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    writer = SingleWriter(database, name="p2-03-watchdog")
    table = registry if registry is not None else ConnectionRegistry()
    return Watchdog(writer, table), writer, table


# ----------------------------------------------------------------- 常量


def test_constants_follow_the_frozen_decision() -> None:
    """`04` §2.1 每 5 秒；§5 第 7 条复核窗口固定 10 秒（不复刻旧系统 ttl/6×2）。"""
    assert WATCHDOG_INTERVAL_SECONDS == 5
    assert timedelta(seconds=10) == REVIEW_WINDOW
    assert set(INFLIGHT_STATUSES) == {"pending", "dispatched", "running"}


# ----------------------------------------------------------------- 召回 / 复核


async def test_recall_returns_only_inflight_tasks(forward_db: Path) -> None:
    """召回只取在飞三态；终态不参与判死。"""
    watchdog, writer, _ = _watchdog(forward_db)
    dispatched = new_task_id()
    running = new_task_id()
    pending = new_task_id()
    done = new_task_id()
    unknown = new_task_id()
    _insert_task(forward_db, task_id=dispatched, status="dispatched")
    _insert_task(forward_db, task_id=running, status="running")
    _insert_task(forward_db, task_id=pending, status="pending")
    _insert_task(forward_db, task_id=done, status="succeeded")
    _insert_task(forward_db, task_id=unknown, status="timeout_unknown")

    await writer.start()
    try:
        candidates = await watchdog.recall()
    finally:
        await writer.close()

    ids = {item.task_id for item in candidates}
    assert ids == {dispatched, running, pending}, "召回必须精确等于在飞三态"
    assert done not in ids and unknown not in ids
    assert len(candidates) == 3


async def test_review_does_not_call_a_task_dead_before_the_window(
    forward_db: Path,
) -> None:
    """S6：刚下发不到 10 秒的任务不会被判死。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=3)),
        created_at=to_rfc3339(now - timedelta(seconds=3)),
    )

    await writer.start()
    try:
        candidates = await watchdog.recall()
        target = next(item for item in candidates if item.task_id == task_id)
        assert await watchdog.review(target, now=now) is False
        condemned = await watchdog.sweep(now=now)
    finally:
        await writer.close()

    assert condemned == []
    row = _row(forward_db, task_id)
    assert row is not None and row["status"] == "dispatched"


async def test_task_007_heartbeat_keeps_a_long_task_alive(forward_db: Path) -> None:
    """TASK-007：长任务持续有心跳，超过统一阈值也不被判死（各自 ttl 复核）。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    # 创建于 2 小时前，但 4 秒前刚有进度：判据是「最后一次活跃」，不是「跑了多久」。
    _insert_task(
        forward_db,
        task_id=task_id,
        status="running",
        created_at=to_rfc3339(now - timedelta(hours=2)),
        dispatched_at=to_rfc3339(now - timedelta(hours=2)),
        last_progress_at=to_rfc3339(now - timedelta(seconds=4)),
    )

    await writer.start()
    try:
        assert await watchdog.sweep(now=now) == []
    finally:
        await writer.close()

    row = _row(forward_db, task_id)
    assert row is not None and row["status"] == "running", "有心跳的长任务不得被误杀"


async def test_last_alive_prefers_progress_then_dispatch_then_created(
    forward_db: Path,
) -> None:
    """三列择一：有进度用进度，没有就用下发时刻，都没有才用创建时刻。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    with_progress = new_task_id()
    with_dispatch = new_task_id()
    only_created = new_task_id()
    _insert_task(
        forward_db,
        task_id=with_progress,
        created_at=to_rfc3339(now - timedelta(hours=1)),
        dispatched_at=to_rfc3339(now - timedelta(minutes=30)),
        last_progress_at=to_rfc3339(now - timedelta(seconds=2)),
    )
    _insert_task(
        forward_db,
        task_id=with_dispatch,
        created_at=to_rfc3339(now - timedelta(hours=1)),
        dispatched_at=to_rfc3339(now - timedelta(seconds=3)),
    )
    _insert_task(
        forward_db,
        task_id=only_created,
        created_at=to_rfc3339(now - timedelta(seconds=4)),
    )

    await writer.start()
    try:
        candidates = {item.task_id: item for item in await watchdog.recall()}
    finally:
        await writer.close()

    progress_alive = Watchdog.last_alive_at(candidates[with_progress])
    assert now - progress_alive < timedelta(seconds=5), "有进度时必须用进度时刻"
    assert now - progress_alive >= timedelta(seconds=1), "进度时刻不能被改成 now"

    dispatch_alive = Watchdog.last_alive_at(candidates[with_dispatch])
    assert now - dispatch_alive < timedelta(seconds=5), "无进度时必须用下发时刻"
    assert now - dispatch_alive > now - progress_alive

    created_alive = Watchdog.last_alive_at(candidates[only_created])
    assert now - created_alive < timedelta(seconds=6), "两列都空时必须用创建时刻"


# ----------------------------------------------------------------- 判死


async def test_task_002_silent_task_becomes_unknown_and_not_retryable(
    forward_db: Path,
) -> None:
    """TASK-002：下发成功后回包丢失 → 静默超窗 → `timeout_unknown` + `E_TASK_UNKNOWN`。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=30)),
        created_at=to_rfc3339(now - timedelta(seconds=30)),
    )

    await writer.start()
    try:
        condemned = await watchdog.sweep(now=now)
    finally:
        await writer.close()

    assert condemned == [task_id]
    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "timeout_unknown"
    assert row["outcome"] == "unknown"
    assert row["error_code"] == "E_TASK_UNKNOWN"
    assert RETRYABLE[ErrorCode(str(row["error_code"]))] is False
    assert row["finished_at"] is not None
    events = _events(forward_db, task_id)
    assert "verdict" in events and "watchdog_audit" in events


async def test_task_003_stays_unknown_after_repeated_sweeps(forward_db: Path) -> None:
    """TASK-003：判死之后系统不再自动重试——后续轮次既不重判、也不改状态。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )

    await writer.start()
    try:
        assert await watchdog.sweep(now=now) == [task_id]
        for index in range(1, 4):
            assert await watchdog.sweep(now=now + timedelta(seconds=5 * index)) == []
    finally:
        await writer.close()

    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "timeout_unknown", "终态不可再迁移"
    assert _events(forward_db, task_id).count("verdict") == 1
    assert _events(forward_db, task_id).count("watchdog_audit") == 1


async def test_task_006_two_workers_condemn_only_once(forward_db: Path) -> None:
    """TASK-006：两个 worker 同时扫到同一条，只产生一次取消/审计（S5 条件更新）。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )

    await writer.start()
    try:
        # 同一时刻两次判死：第二个必须拿 rowcount=0，不算「由本次判死」。
        first = await watchdog.condemn(task_id, now=now)
        second = await watchdog.condemn(task_id, now=now)
    finally:
        await writer.close()

    assert first is True
    assert second is False
    assert _events(forward_db, task_id).count("verdict") == 1


async def test_task_005_audit_failure_keeps_the_watch_row(
    forward_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TASK-005：审计写失败 → 监察行保留，任务不被静默删除（`01` §13）。"""
    watchdog, writer, registry = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )

    async def failing_audit(candidate: object, moment: object) -> bool:
        return False

    await writer.start()
    try:
        monkeypatch.setattr(watchdog, "_audit", failing_audit)
        condemned = await watchdog.sweep(now=now)
        audited = await watchdog.has_audit(task_id)
    finally:
        await writer.close()

    assert condemned == [], "审计没落就不算收尾"
    assert audited is False
    row = _row(forward_db, task_id)
    assert row is not None, "监察行必须保留，不得静默删除"
    assert row["status"] == "timeout_unknown", "状态已条件更新，但行还在"
    assert registry is not None


async def test_verdict_forwards_cancel_to_edge(forward_db: Path) -> None:
    """四步的第 2 步：判死时把 `control(cancel)` 下发给该会话的 edge。"""
    registry = ConnectionRegistry()
    sent: list[dict[str, object]] = []

    class _RecordingSocket:
        async def send_json(self, payload: dict[str, object]) -> None:
            sent.append(payload)

    watchdog, writer, _ = _watchdog(forward_db, registry=registry)
    now = utc_now()
    conn_id = new_conn_id()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        conn_id=conn_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )
    socket = cast(WebSocket, _RecordingSocket())
    registry.add_session(
        Session(
            conn_id=conn_id,
            owner=CLIENT_ID,
            device_id=DEVICE_ID,
            client_ws=socket,
            edge_ws=socket,
            created_at=now,
        )
    )

    await writer.start()
    try:
        assert await watchdog.sweep(now=now) == [task_id]
    finally:
        await writer.close()

    assert len(sent) == 1
    assert sent[0]["type"] == "control"
    assert sent[0]["op"] == "cancel"
    assert sent[0]["task_id"] == task_id


async def test_verdict_without_session_still_condemns(forward_db: Path) -> None:
    """会话已经不在（edge 早已掉线）：仍然判死并审计，只是没有地方可下发取消。"""
    watchdog, writer, _ = _watchdog(forward_db)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )

    await writer.start()
    try:
        assert await watchdog.sweep(now=now) == [task_id]
    finally:
        await writer.close()

    row = _row(forward_db, task_id)
    assert row is not None and row["status"] == "timeout_unknown"
    assert "watchdog_audit" in _events(forward_db, task_id)


# ----------------------------------------------------------------- 扫描循环


async def test_start_is_idempotent(forward_db: Path) -> None:
    """重复 `start()` 不起第二个循环（lifespan 与测试夹具可能各调一次）。"""
    watchdog, writer, _ = _watchdog(forward_db)
    await writer.start()
    try:
        watchdog.start()
        watchdog.start()
        assert watchdog.loop_task is not None
        await asyncio.sleep(0)
        assert watchdog.loop_task is not None
    finally:
        await watchdog.stop()
        await writer.close()


async def test_stop_without_start_is_a_noop(forward_db: Path) -> None:
    """没启动就 `stop()` 不抛（关闭路径不能因为「本来就没跑」而失败）。"""
    watchdog, writer, _ = _watchdog(forward_db)
    await writer.start()
    try:
        await watchdog.stop()
    finally:
        await writer.close()


async def test_loop_condemns_a_silent_task_by_itself(forward_db: Path) -> None:
    """循环真的会扫：间隔调成 0.01 秒，静默任务无需外部驱动也会被判死。"""
    database = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    writer = SingleWriter(database, name="p2-03-loop")
    watchdog = Watchdog(writer, ConnectionRegistry(), interval_seconds=0.01)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )

    await writer.start()
    try:
        watchdog.start()
        for _ in range(200):
            await asyncio.sleep(0.01)
            row = _row(forward_db, task_id)
            if row is not None and row["status"] == "timeout_unknown":
                break
    finally:
        await watchdog.stop()
        await writer.close()

    row = _row(forward_db, task_id)
    assert row is not None and row["status"] == "timeout_unknown", "循环必须自己判死"


async def test_loop_survives_a_failing_sweep(
    forward_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单轮抛异常不终止循环：第一轮炸掉，第二轮照常判死。"""
    database = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    writer = SingleWriter(database, name="p2-03-loop-fail")
    watchdog = Watchdog(writer, ConnectionRegistry(), interval_seconds=0.01)
    now = utc_now()
    task_id = new_task_id()
    _insert_task(
        forward_db,
        task_id=task_id,
        dispatched_at=to_rfc3339(now - timedelta(seconds=60)),
        created_at=to_rfc3339(now - timedelta(seconds=60)),
    )

    calls: list[int] = []
    original = watchdog.sweep

    async def flaky_sweep(*, now: object = None) -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("本轮故意炸掉")
        return await original()

    monkeypatch.setattr(watchdog, "sweep", flaky_sweep)

    await writer.start()
    try:
        watchdog.start()
        for _ in range(300):
            await asyncio.sleep(0.01)
            row = _row(forward_db, task_id)
            if row is not None and row["status"] == "timeout_unknown":
                break
    finally:
        await watchdog.stop()
        await writer.close()

    assert len(calls) >= 2, "炸一轮后必须继续"
    row = _row(forward_db, task_id)
    assert row is not None and row["status"] == "timeout_unknown"
