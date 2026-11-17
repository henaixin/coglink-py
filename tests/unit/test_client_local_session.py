"""本机会话的执行内核（P10-04a）。"""

from __future__ import annotations

import asyncio
from dataclasses import fields

from coglink.client.local_exec import LOCAL_DEVICE_ID, is_local, run_local
from coglink.client.sessions import Session, SessionState, SessionTable
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

PROTOCOL_FIELDS = {
    "conn_id",
    "device_id",
    "device_name",
    "purpose",
    "state",
    "connected_at",
    "last_activity_at",
}


def test_local_session_is_ready_without_ws() -> None:
    """P10-013 的内核部分：本机会话建好即 `ready`，且不持有任何连接对象。

    「零帧」的证明方式选**静态证明**：`Session` 是 frozen+slots 数据类，字段集合
    恰为 `11` §7.2 的会话字段（下面逐项断言），没有 `ws` / `socket` / `writer` /
    `send` 这类出口；`open_local` 的参数里也没有任何发送端可注入。也就是说，
    不是「发送次数恰好为 0」，而是**根本没有能发帧的东西**。
    """
    table = SessionTable()
    session = table.open_local()

    assert session.state is SessionState.READY
    assert session.device_id == LOCAL_DEVICE_ID == "local"
    assert table.get(session.conn_id) is session
    assert table.active() is session
    assert table.resolve(None) is session

    assert {item.name for item in fields(Session)} == PROTOCOL_FIELDS
    for forbidden in ("ws", "socket", "writer", "send"):
        assert not hasattr(session, forbidden)


def test_run_local_dispatches_to_registry() -> None:
    seen: list[TaskMessage] = []

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        seen.append(task)
        await sink.report("running", "本地执行")  # type: ignore[attr-defined]
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"ok": True},
        )

    result = asyncio.run(run_local("fake", {"arg": 1}, registry={"fake": handler}))

    assert result.outcome is TaskOutcome.SUCCEEDED
    assert result.data == {"ok": True}
    assert len(seen) == 1
    assert seen[0].params == {"arg": 1}
    assert seen[0].action == "fake"
    assert seen[0].heartbeat_interval_ms == 0
    # 进度走的是丢弃 sink：上报了也不会有任何帧离开本进程。
    assert is_local("LOCAL") and is_local("local") and not is_local("remote")
