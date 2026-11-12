"""P2-02 / TASK-014：100 并发写任务状态，无 `database is locked`，状态最终正确。

用真实 `SingleWriter` + 真实 SQLite（不启 app、不 mock 写队列）并发驱动
`TaskManager` 的持久化核心：100 个不同任务同时建、同时收结果；再让 100 个结果
同时抢同一个任务，验「终态只写一次」。单写者队列把事务串行化，是这里不会
`database is locked` 的原因；若实现里私自开第二条连接直写，这两个用例都会红。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from coglink.center.forward.registry import ConnectionRegistry
from coglink.center.forward.tasks import TaskManager
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.protocol.errors import ErrorCode
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

CLIENT_ID = "client-lab"
DEVICE_ID = "dev-1"


def _task(task_id: str) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=task_id,
        conn_id=new_conn_id(),
        action="tcp_probe",
        params={"host": "10.0.0.20", "port": 443, "timeout_ms": 2000},
        heartbeat_interval_ms=30_000,
        deadline_ms=1_800_000,
        stale_ttl_ms=65_000,
    )


def _result(task_id: str) -> ResultMessage:
    return ResultMessage(
        request_id=new_request_id(),
        task_id=task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data={"ok": True, "exit_code": 0, "stdout": "connected", "stderr": "", "duration_ms": 3},
    )


def _open(forward_db: Path) -> tuple[SingleWriter, TaskManager]:
    database = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    writer = SingleWriter(database, name="p2-02-concurrency")
    return writer, TaskManager(writer, ConnectionRegistry())


def _counts(forward_db: Path) -> tuple[int, int, int]:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        succeeded = conn.execute("SELECT COUNT(*) FROM task WHERE status = 'succeeded'").fetchone()[
            0
        ]
        result_events = conn.execute(
            "SELECT COUNT(*) FROM task_event WHERE event_type = 'result'"
        ).fetchone()[0]
        late_events = conn.execute(
            "SELECT COUNT(*) FROM task_event WHERE event_type = 'late_result'"
        ).fetchone()[0]
        return int(succeeded), int(result_events), int(late_events)
    finally:
        conn.close()


async def test_task_014_concurrent_writes_are_serialized(forward_db: Path) -> None:
    writer, manager = _open(forward_db)
    await writer.start()
    try:
        task_ids = [new_task_id() for _ in range(100)]

        await asyncio.gather(
            *(
                manager.create_dispatched(_task(task_id), client_id=CLIENT_ID, device_id=DEVICE_ID)
                for task_id in task_ids
            )
        )
        await asyncio.gather(*(manager.finalize_result(_result(task_id)) for task_id in task_ids))

        succeeded, result_events, late_events = _counts(forward_db)
        assert succeeded == 100, "100 个并发任务最终都应为 succeeded"
        assert result_events == 100, "每个任务恰好一条 result 事件"
        assert late_events == 0

        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            assert conn.execute("SELECT COUNT(*) FROM task_output").fetchone()[0] == 100
        finally:
            conn.close()
    finally:
        await writer.close()


async def test_task_014_same_task_finalizes_only_once(forward_db: Path) -> None:
    writer, manager = _open(forward_db)
    await writer.start()
    try:
        task_id = new_task_id()
        await manager.create_dispatched(_task(task_id), client_id=CLIENT_ID, device_id=DEVICE_ID)

        await asyncio.gather(*(manager.finalize_result(_result(task_id)) for _ in range(100)))

        succeeded, result_events, late_events = _counts(forward_db)
        assert succeeded == 1
        assert result_events == 1, "终态只写一次：只有第一个 result 生效"
        assert late_events == 99, "其余 99 个并发结果只记为 late_result"

        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            assert conn.execute("SELECT COUNT(*) FROM task_output").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        await writer.close()


async def test_task_014_session_lost_is_expired_not_unknown(forward_db: Path) -> None:
    """会话已被标成 `lost`：`E_SESSION_EXPIRED`（可重试），绝不 unknown，也不下发。

    直接驱动 `TaskManager.on_task`（与 WS 入口同一条路径），会话表由测试持有，
    验的是判据本身而不是网络时序。`Session` 的两端 socket 用哨兵对象——本路径在
    转发之前就失败了，不会真的用到它们。
    """
    from typing import cast

    from fastapi import WebSocket

    from coglink.center.forward.auth import Principal
    from coglink.center.forward.registry import ConnectionRegistry, Session
    from coglink.center.forward.tasks import TaskManager
    from coglink.common.errors import CogLinkError
    from coglink.common.time import utc_now
    from coglink.protocol.ws import WsRole

    writer, _ = _open(forward_db)
    registry = ConnectionRegistry()
    manager = TaskManager(writer, registry)
    task = _task(new_task_id())
    sentinel = cast(WebSocket, object())
    registry.add_session(
        Session(
            conn_id=task.conn_id,
            owner=CLIENT_ID,
            device_id=DEVICE_ID,
            client_ws=sentinel,
            edge_ws=sentinel,
            created_at=utc_now(),
            state="lost",
        )
    )
    principal = Principal(
        principal_id="principal-lab",
        role=WsRole.CLIENT,
        entity_id=CLIENT_ID,
        capabilities=(),
    )

    await writer.start()
    try:
        with pytest.raises(CogLinkError) as info:
            await manager.on_task(principal, task.model_dump(mode="json"), task.request_id)
    finally:
        await writer.close()

    assert info.value.code is ErrorCode.E_SESSION_EXPIRED
    assert info.value.retryable is True

    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        row = conn.execute(
            "SELECT status, outcome, error_code, dispatched_at FROM task WHERE task_id = ?",
            (task.task_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == "timeout_not_started"
    assert row[1] == "not_executed"
    assert row[2] == "E_SESSION_EXPIRED"
    assert row[3] is None
