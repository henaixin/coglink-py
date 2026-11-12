"""P2-04：任务等待者与发送前持久化（TASK-004，`11` §3.4、`06`「发送前持久化」）。

用真实的 `SingleWriter` + 真实 SQLite，不 mock 存储层：本包要证明的正是「落盘发生在
发帧之前」，把存储层换成假的就什么都没证明。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from coglink.client.tasks import LocalTaskStore, params_md5
from coglink.client.waiter import TaskWaiter, local_timeout_error
from coglink.common.db import SingleWriter
from coglink.common.time import utc_now
from coglink.protocol.errors import RETRYABLE, ErrorCode
from coglink.protocol.ws import ResultMessage, TaskOutcome


@pytest.fixture
def tasks_db(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    database = LocalTaskStore.database(state)
    database.migrate()
    return state / "tasks.db"


async def _writer(tasks_db: Path) -> SingleWriter:
    database = LocalTaskStore.database(tasks_db.parent)
    writer = SingleWriter(database, name="p2-04-waiter")
    await writer.start()
    return writer


def _result(task_id: str, outcome: TaskOutcome = TaskOutcome.SUCCEEDED) -> ResultMessage:
    return ResultMessage(
        request_id="req-late",
        task_id=task_id,
        outcome=outcome,
        data={"connected": True, "latency_ms": 3},
    )


def _row(tasks_db: Path, task_id: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(tasks_db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM local_task WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        conn.close()


# ----------------------------------------------------------------- 建表


def test_local_task_table_is_the_only_one_from_3_4(tasks_db: Path) -> None:
    """§5 第 6 条：`11` §3.4 里本轮只落 `local_task`，其余表仍归 R3。"""
    conn = sqlite3.connect(tasks_db)
    try:
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        conn.close()

    assert "local_task" in names
    for other in ("kb_meta", "kb_mirror", "kb_doc", "kb_sync_state"):
        assert other not in names, f"{other} 属 R3，本轮不得出现"


# ----------------------------------------------------------------- TASK-004


async def test_task_004_result_before_waiter_still_delivered(tasks_db: Path) -> None:
    """TASK-004：极快结果早于等待者登记——靠发送前持久化仍能正确交付。

    构造的顺序就是灾难现场：`prepare`（= 落盘 + 建槽）→ **立刻** `deliver`（结果到了，
    此时还没有任何协程在 `await`）→ 之后才 `wait`。收得到就说明机制成立。
    """
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        await waiter.prepare(
            task_id="task-fast",
            request_id="req-fast",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        # 结果在任何人 await 之前就到了。
        assert await waiter.deliver(_result("task-fast")) is True
        outcome = await waiter.wait("task-fast", request_id="req-fast", timeout_seconds=5)
    finally:
        await writer.close()

    assert outcome.arrived, "早到的结果必须能交付"
    assert outcome.result is not None
    assert outcome.result.outcome is TaskOutcome.SUCCEEDED
    row = _row(tasks_db, "task-fast")
    assert row is not None and row["status"] == "succeeded"


async def test_task_004_persist_happens_before_delivery(tasks_db: Path) -> None:
    """落盘必须早于结果到达：`deliver` 时库里已经有这一行（否则无从推进状态）。"""
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        await waiter.prepare(
            task_id="task-order",
            request_id="req-order",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        assert _row(tasks_db, "task-order") is not None, "`prepare` 返回时盘上必须已有行"
        assert await waiter.deliver(_result("task-order")) is True
    finally:
        await writer.close()

    row = _row(tasks_db, "task-order")
    assert row is not None and row["status"] == "succeeded"


async def test_deliver_unknown_task_is_not_recorded(tasks_db: Path) -> None:
    """从没登记过的 `task_id`：`deliver` 返回 False，且**不**凭空造行。"""
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        assert await waiter.deliver(_result("task-ghost")) is False
    finally:
        await writer.close()

    assert _row(tasks_db, "task-ghost") is None, "协议外的结果不得落盘"


async def test_wait_returns_the_arrived_result_when_called_after(tasks_db: Path) -> None:
    """正常时序（先 wait 后 deliver）也必须工作，且只收一次。"""
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        await waiter.prepare(
            task_id="task-normal",
            request_id="req-normal",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        pending = asyncio.create_task(
            waiter.wait("task-normal", request_id="req-normal", timeout_seconds=5)
        )
        await asyncio.sleep(0)
        assert await waiter.deliver(_result("task-normal")) is True
        outcome = await pending
    finally:
        await writer.close()

    assert outcome.arrived
    assert waiter.pending_count == 0, "取走后槽必须释放"


async def test_wait_on_unregistered_task_raises(tasks_db: Path) -> None:
    """没 `prepare` 就 `wait` 是编程错误，明确抛：不静默等一个永远不会来的结果。"""
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        with pytest.raises(KeyError):
            await waiter.wait("task-never", request_id="req-never", timeout_seconds=1)
    finally:
        await writer.close()


# ----------------------------------------------------------------- 超时


async def test_timeout_yields_unknown_and_is_not_retryable(tasks_db: Path) -> None:
    """本地等不到结果 → `E_TASK_UNKNOWN` + `retryable=false`，本地行转 `timeout_unknown`。"""
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        await waiter.prepare(
            task_id="task-slow",
            request_id="req-slow",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        outcome = await waiter.wait("task-slow", request_id="req-slow", timeout_seconds=0.01)
    finally:
        await writer.close()

    assert not outcome.arrived
    assert outcome.error is not None
    assert outcome.error.code is ErrorCode.E_TASK_UNKNOWN
    assert outcome.error.retryable is False
    assert RETRYABLE[ErrorCode.E_TASK_UNKNOWN] is False
    row = _row(tasks_db, "task-slow")
    assert row is not None and row["status"] == "timeout_unknown"


def test_local_timeout_error_shape() -> None:
    """错误对象自带 source=client，且 retryable 与码表一致。"""
    error = local_timeout_error("req-shape")
    assert error.code is ErrorCode.E_TASK_UNKNOWN
    assert error.retryable is False
    assert error.source.value == "local-client"


async def test_cancelled_wait_propagates_and_keeps_status(tasks_db: Path) -> None:
    """调用方取消：槽释放、`CancelledError` 上抛、落盘状态**不**改。"""
    writer = await _writer(tasks_db)
    try:
        waiter = TaskWaiter(LocalTaskStore(writer))
        await waiter.prepare(
            task_id="task-cancel-me",
            request_id="req-cancel-me",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        pending = asyncio.create_task(
            waiter.wait("task-cancel-me", request_id="req-cancel-me", timeout_seconds=5)
        )
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        await writer.close()

    assert _row(tasks_db, "task-cancel-me")["status"] == "dispatched", "取消不改本地状态"


# ----------------------------------------------------------------- 落盘口径


async def test_params_are_redacted_and_hashed(tasks_db: Path) -> None:
    """只存脱敏 JSON 与 MD5：密码类字段不得以明文出现在库里。"""
    params: dict[str, object] = {
        "host": "10.0.0.10",
        "port": 443,
        "password": "s3cret-should-not-land",
    }
    writer = await _writer(tasks_db)
    try:
        store = LocalTaskStore(writer)
        await store.create(
            task_id="task-redact", request_id="req-redact", action="tcp_probe", params=params
        )
    finally:
        await writer.close()

    row = _row(tasks_db, "task-redact")
    assert row is not None
    assert "s3cret-should-not-land" not in str(row["params_redacted_json"])
    assert row["params_md5"] == params_md5(params)


async def test_duplicate_task_id_is_rejected(tasks_db: Path) -> None:
    """重复 `task_id` 直接失败：静默覆盖会让两个结果抢同一行。"""
    writer = await _writer(tasks_db)
    try:
        store = LocalTaskStore(writer)
        await store.create(
            task_id="task-dup", request_id="req-1", action="tcp_probe", params={"port": 443}
        )
        with pytest.raises(sqlite3.IntegrityError):
            await store.create(
                task_id="task-dup", request_id="req-2", action="tcp_probe", params={"port": 80}
            )
    finally:
        await writer.close()


async def test_terminal_status_is_written_once(tasks_db: Path) -> None:
    """终态只写一次：已终态的行不再迁移（迟到结果不得覆盖）。"""
    writer = await _writer(tasks_db)
    try:
        store = LocalTaskStore(writer)
        await store.create(
            task_id="task-once", request_id="req-once", action="tcp_probe", params={"port": 443}
        )
        assert await store.mark_status("task-once", "cancelled") is True
        assert await store.mark_status("task-once", "succeeded") is False
    finally:
        await writer.close()

    assert _row(tasks_db, "task-once")["status"] == "cancelled"


async def test_pending_after_crash_returns_only_non_terminal(tasks_db: Path) -> None:
    """崩溃重开：只捞出没终态的行，不猜、不自动收敛（`11` §3.4 末段）。"""
    writer = await _writer(tasks_db)
    try:
        store = LocalTaskStore(writer)
        for task_id in ("task-a", "task-b", "task-c"):
            await store.create(
                task_id=task_id,
                request_id=f"req-{task_id}",
                action="tcp_probe",
                params={"port": 443},
                now=utc_now(),
            )
        await store.mark_status("task-b", "succeeded")
        pending = await store.pending_after_crash()
    finally:
        await writer.close()

    assert {item.task_id for item in pending} == {"task-a", "task-c"}
