"""P2-04：下发前失败的分界（TASK-001，`05` §五 断线分界表）。

这张表只有两行，而它们的区别决定了用户要不要去现场：

| 断在哪 | 结论 | 能不能重试 |
|---|---|---|
| 帧还没发出去 | `E_TASK_NOT_STARTED` / 会话类错误 | 能，等价于没发过 |
| 帧已发出去、结果没回来 | `E_TASK_UNKNOWN` | **不能**，可能已经执行了 |

本文件的全部用例都在钉这条界：客户端侧用真实 app、真实落盘行，逼出「发不出去」
和「发出去了但断开」两种情形，并逐条断言码、`retryable`、以及`local_task` 行的状态。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from coglink.client.tasks import LocalTaskStore
from coglink.client.waiter import TaskWaiter
from coglink.client.ws import ClientConnectionError, ClientWs, new_task_message
from coglink.common.db import SingleWriter
from coglink.common.ids import new_conn_id
from coglink.protocol.errors import RETRYABLE, ErrorCode


@pytest.fixture
def tasks_db(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    LocalTaskStore.database(state).migrate()
    return state / "tasks.db"


def _store(tasks_db: Path) -> tuple[LocalTaskStore, SingleWriter]:
    database = LocalTaskStore.database(tasks_db.parent)
    writer = SingleWriter(database, name="p2-04-dispatch")
    return LocalTaskStore(writer), writer


def _status(tasks_db: Path, task_id: str) -> str | None:
    conn = sqlite3.connect(tasks_db)
    try:
        row = conn.execute("SELECT status FROM local_task WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


class _Dead:
    """一个已经断掉的 socket：任何发送都失败。"""

    async def send_json(self, payload: object) -> None:
        raise ConnectionError("socket closed")

    async def receive_json(self) -> dict[str, object]:
        raise ConnectionError("socket closed")


# ----------------------------------------------------------------- TASK-001


async def test_task_001_send_before_disconnect_fails_as_not_started(tasks_db: Path) -> None:
    """TASK-001：连接已断开时下发 → `E_TASK_NOT_STARTED`（可重试），**不得** unknown。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        socket = _Dead()
        ws = ClientWs(socket=socket, waiter=waiter)  # type: ignore[arg-type]
        # 模拟读循环已经结束：连接被标为关闭。
        ws.mark_closed()

        message = new_task_message(
            conn_id=new_conn_id(),
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
            heartbeat_interval_ms=30000,
            deadline_ms=1800000,
            stale_ttl_ms=65000,
        )
        with pytest.raises(ClientConnectionError) as info:
            await ws.send_task(message)
    finally:
        await writer.close()

    error = info.value.error
    assert error.code is ErrorCode.E_TASK_NOT_STARTED
    assert error.retryable is True, "发送前失败必须可重试"
    assert error.code is not ErrorCode.E_TASK_UNKNOWN
    assert RETRYABLE[ErrorCode.E_TASK_NOT_STARTED] is True


async def test_task_001_not_started_leaves_no_local_row(tasks_db: Path) -> None:
    """「没发出去」就不该有落盘行：行代表「可能已下发」，凭空留一行会污染崩溃恢复。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        ws = ClientWs(socket=_Dead(), waiter=TaskWaiter(store))  # type: ignore[arg-type]
        ws.mark_closed()
        message = new_task_message(
            conn_id=new_conn_id(),
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
            heartbeat_interval_ms=30000,
            deadline_ms=1800000,
            stale_ttl_ms=65000,
        )
        with pytest.raises(ClientConnectionError):
            await ws.send_task(message)
    finally:
        await writer.close()

    assert _status(tasks_db, message.task_id) is None


async def test_task_001_connected_but_send_raises(tasks_db: Path) -> None:
    """连接「看着」还在、写出去却抛异常：错误向上传播，不落成 unknown。

    这是发送前失败的另一条路径（对端刚断、本端还没感知）。此时帧没有送达，
    结论仍是「未执行」，所以既不登记等待、也不改任何状态。
    """
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        ws = ClientWs(socket=_Dead(), waiter=waiter)  # type: ignore[arg-type]
        message = new_task_message(
            conn_id=new_conn_id(),
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
            heartbeat_interval_ms=30000,
            deadline_ms=1800000,
            stale_ttl_ms=65000,
        )
        # 这里故意**不** prepare：调用方在发帧失败后不该登记等待。
        with pytest.raises(ConnectionError):
            await ws.send_task(message)
    finally:
        await writer.close()

    assert _status(tasks_db, message.task_id) is None, "没发出去就没有行"


async def test_task_001_disconnect_after_dispatch_is_unknown(tasks_db: Path) -> None:
    """对照行：帧已发出去、之后断开 → `E_TASK_UNKNOWN`，**不可**重试。

    这条与上面几条合起来才是「分界」：同样的「断开」，位置不同结论相反。
    """
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        ws = ClientWs(socket=_Dead(), waiter=waiter)  # type: ignore[arg-type]
        await waiter.prepare(
            task_id="task-sent",
            request_id="req-sent",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        affected = await ws.mark_disconnected()
        outcome = await waiter.wait("task-sent", request_id="req-sent", timeout_seconds=1)
    finally:
        await writer.close()

    assert affected == ["task-sent"]
    assert outcome.arrived, "断开要把在途任务以 unknown 结果交付给等待者"
    assert outcome.result is not None
    assert outcome.result.outcome.value == "unknown"
    assert outcome.result.error is not None
    assert outcome.result.error.code is ErrorCode.E_TASK_UNKNOWN
    assert outcome.result.error.retryable is False
    assert _status(tasks_db, "task-sent") == "timeout_unknown"


async def test_task_001_center_side_rejects_unknown_session(
    center: TestClient, tasks_db: Path, creds: dict[str, str]
) -> None:
    """服务端一侧的同一条界：会话不存在时 center 回可重试码，不是在飞 unknown。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        with center.websocket_connect("/ws/v1/client") as socket:
            ws = ClientWs(socket=socket, waiter=TaskWaiter(store))  # type: ignore[arg-type]
            await ws.register(
                entity_id=creds["client_id"],
                secret=creds["client_token"],
                client_version="1.0.0",
            )
            # 注册后服务端推一条 peers 快照，先读掉，否则下面读到的不是 error。
            await ws.receive_one()
            message = new_task_message(
                conn_id=new_conn_id(),  # 从未 connect_request 过
                action="tcp_probe",
                params={"host": "10.0.0.10", "port": 443},
                heartbeat_interval_ms=30000,
                deadline_ms=1800000,
                stale_ttl_ms=65000,
            )
            await ws.send_task(message)
            frame = await ws.receive_raw()
    finally:
        await writer.close()

    assert frame["type"] == "error"
    error = frame["error"]
    assert isinstance(error, dict)
    code = ErrorCode(error["code"])
    assert code in {
        ErrorCode.E_TASK_NOT_STARTED,
        ErrorCode.E_SESSION_EXPIRED,
        ErrorCode.E_DEVICE_OFFLINE,
    }, f"下发前失败必须是这三类之一，实际 {code}"
    assert RETRYABLE[code] is True, "下发前失败必须可重试"
    assert code is not ErrorCode.E_TASK_UNKNOWN
