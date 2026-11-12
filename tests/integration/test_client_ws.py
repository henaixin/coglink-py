"""P2-04：local-client 的 WS 连接（`05` §三、§3.5、§四）。

跑在真实 app 上：`ClientWs` 直接拿 `WebSocketTestSession` 当 socket（它满足
`send_json` / `receive_json` 的最小接口），所以这里验的是真实注册往返、真实 `peers`
快照、真实 `ping`/`pong`，不是桩。

`TaskWaiter` 与 `LocalTaskStore` 也是真的（真 SQLite），因为「结果早到」这条
时序只有在真实落盘 + 真实等待表都在场时才有意义。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient, WebSocketTestSession

from coglink.client.tasks import LocalTaskStore
from coglink.client.waiter import TaskWaiter
from coglink.client.ws import (
    DEFAULT_HEARTBEAT_MS,
    ClientConnectionError,
    ClientWs,
    new_task_message,
)
from coglink.common.db import SingleWriter
from coglink.common.ids import new_conn_id, new_request_id
from coglink.edge.runner import ActionRegistry
from coglink.edge.runner import Runner as EdgeRunner
from coglink.edge.ws import EdgeConnectionError, EdgeWs
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome


@pytest.fixture
def tasks_db(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    LocalTaskStore.database(state).migrate()
    return state / "tasks.db"


def _store(tasks_db: Path) -> tuple[LocalTaskStore, SingleWriter]:
    database = LocalTaskStore.database(tasks_db.parent)
    writer = SingleWriter(database, name="p2-04-client-ws")
    return LocalTaskStore(writer), writer


def _local_row(tasks_db: Path, task_id: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(tasks_db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM local_task WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        conn.close()


# ----------------------------------------------------------------- 注册


async def test_register_sets_heartbeat_and_receives_peers(
    center: TestClient, creds: dict[str, str], tasks_db: Path
) -> None:
    """注册成功：拿到 `heartbeat_interval_ms`，并收到带本地时刻的 `peers` 快照。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        with center.websocket_connect("/ws/v1/client") as socket:
            ws = ClientWs(socket=socket, waiter=TaskWaiter(store))
            frame = await ws.register(
                entity_id=creds["client_id"],
                secret=creds["client_token"],
                client_version="1.0.0",
            )
            assert frame["ok"] is True
            assert ws.heartbeat_interval_ms > 0
            # 注册后服务端推 peers 快照；`on_frame` 记录本地收到时刻。
            await ws.on_frame(socket.receive_json())
            assert ws.peers_received_at is not None, "本地必须记收到时刻（§5 第 3 条）"
            assert isinstance(ws.peers, list)
    finally:
        await writer.close()


async def test_register_with_bad_secret_raises(
    center: TestClient, creds: dict[str, str], tasks_db: Path
) -> None:
    """错误口令：抛 `ClientConnectionError` 且携带统一错误对象，不静默继续。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        with center.websocket_connect("/ws/v1/client") as socket:
            ws = ClientWs(socket=socket, waiter=TaskWaiter(store))
            with pytest.raises(ClientConnectionError) as info:
                await ws.register(
                    entity_id=creds["client_id"],
                    secret="wrong-token",
                    client_version="1.0.0",
                )
            assert info.value.error.code.value.startswith("E_")
    finally:
        await writer.close()


async def test_register_sends_real_secret_not_mask(
    center: TestClient, creds: dict[str, str], tasks_db: Path
) -> None:
    """线上帧里的 `secret` 必须是真口令，不是 `SecretStr` 的掩码。

    `model_dump(mode="json")` 会把 `SecretStr` 打成 `"**********"`——那个形状发给服务端
    等价于发错口令。这条用例钉的是「掩码只用于日志，不用于线上」，而注册成功本身
    （上一条用例）就是它生效的证据；这里额外把线下帧内容抓出来直接断言。
    """
    store, writer = _store(tasks_db)
    await writer.start()
    captured: list[dict[str, object]] = []

    class _Capture:
        def __init__(self, inner: WebSocketTestSession) -> None:
            self._inner = inner

        def send_json(self, payload: object) -> None:
            captured.append(dict(payload))  # type: ignore[arg-type]
            self._inner.send_json(payload)  # type: ignore[arg-type]

        def receive_json(self) -> dict[str, object]:
            return self._inner.receive_json()

    try:
        with center.websocket_connect("/ws/v1/client") as socket:
            ws = ClientWs(socket=_Capture(socket), waiter=TaskWaiter(store))  # type: ignore[arg-type]
            await ws.register(
                entity_id=creds["client_id"],
                secret=creds["client_token"],
                client_version="1.0.0",
            )
    finally:
        await writer.close()

    assert captured, "必须真的发了注册帧"
    assert captured[0]["type"] == "register"
    assert captured[0]["secret"] == creds["client_token"], "线上必须发真口令"
    assert captured[0]["secret"] != "**********"


# ----------------------------------------------------------------- 帧分派


async def test_result_frame_is_delivered_to_waiter(center: TestClient, tasks_db: Path) -> None:
    """`result` 帧交给等待者：本地行推进到终态，等待者拿到结果。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        with center.websocket_connect("/ws/v1/client") as socket:
            ws = ClientWs(socket=socket, waiter=waiter)
            await waiter.prepare(
                task_id="task-ws-1",
                request_id="req-ws-1",
                action="tcp_probe",
                params={"host": "10.0.0.10", "port": 443},
            )
            # 结果早到：还没有协程在 wait。
            await ws.on_frame(
                {
                    "type": "result",
                    "request_id": "req-ws-1",
                    "task_id": "task-ws-1",
                    "outcome": "succeeded",
                    "data": {"connected": True, "latency_ms": 2},
                }
            )
            outcome = await waiter.wait("task-ws-1", request_id="req-ws-1", timeout_seconds=5)
    finally:
        await writer.close()

    assert outcome.arrived
    assert outcome.result is not None and outcome.result.outcome is TaskOutcome.SUCCEEDED
    conn = sqlite3.connect(tasks_db)
    try:
        status = conn.execute(
            "SELECT status FROM local_task WHERE task_id = 'task-ws-1'"
        ).fetchone()
    finally:
        conn.close()
    assert status is not None and status[0] == "succeeded"


async def test_progress_frame_goes_to_callback(center: TestClient, tasks_db: Path) -> None:
    """`progress` 只回调，不改任务状态（状态由 center 与 `result` 决定）。"""
    store, writer = _store(tasks_db)
    await writer.start()
    seen: list[tuple[str, str, int]] = []

    async def on_progress(task_id: str, phase: str, elapsed: int) -> None:
        seen.append((task_id, phase, elapsed))

    try:
        with center.websocket_connect("/ws/v1/client") as socket:
            ws = ClientWs(socket=socket, waiter=TaskWaiter(store), on_progress=on_progress)
            await ws.on_frame(
                {
                    "type": "progress",
                    "request_id": "req-p",
                    "task_id": "task-p",
                    "phase": "running",
                    "elapsed_ms": 1200,
                }
            )
    finally:
        await writer.close()

    assert seen == [("task-p", "running", 1200)]


async def test_ping_gets_pong(tasks_db: Path) -> None:
    """`05` §3.5：收到 `ping` 必须回 `pong`，否则服务端会判连接失活。"""
    store, writer = _store(tasks_db)
    await writer.start()
    sent: list[dict[str, object]] = []

    class _Recorder:
        async def send_json(self, payload: object) -> None:
            sent.append(dict(payload))  # type: ignore[arg-type]

        async def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该在这里读")

    try:
        ws = ClientWs(socket=_Recorder(), waiter=TaskWaiter(store))  # type: ignore[arg-type]
        await ws.on_frame({"type": "ping", "request_id": new_request_id()})
    finally:
        await writer.close()

    assert sent and sent[0]["type"] == "pong"


async def test_result_for_unregistered_task_is_ignored(tasks_db: Path) -> None:
    """未登记任务的结果：忽略、不落盘（协议外的结果不得污染审计）。"""
    store, writer = _store(tasks_db)
    await writer.start()

    class _Quiet:
        async def send_json(self, payload: object) -> None:
            return None

        async def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该在这里读")

    try:
        ws = ClientWs(socket=_Quiet(), waiter=TaskWaiter(store))  # type: ignore[arg-type]
        await ws.on_frame(
            {
                "type": "result",
                "request_id": "req-ghost",
                "task_id": "task-ghost",
                "outcome": "succeeded",
            }
        )
        assert await store.get("task-ghost") is None
    finally:
        await writer.close()


# ----------------------------------------------------------------- 断开


async def test_disconnect_marks_inflight_as_unknown(tasks_db: Path) -> None:
    """断开：在途任务收敛为 `timeout_unknown`，且 `retryable=false`（`05` §五）。"""
    store, writer = _store(tasks_db)
    await writer.start()

    class _Quiet:
        async def send_json(self, payload: object) -> None:
            return None

        async def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该在这里读")

    try:
        waiter = TaskWaiter(store)
        ws = ClientWs(socket=_Quiet(), waiter=waiter)  # type: ignore[arg-type]
        await waiter.prepare(
            task_id="task-inflight",
            request_id="req-inflight",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        affected = await ws.mark_disconnected()
        task = await store.get("task-inflight")
    finally:
        await writer.close()

    assert affected == ["task-inflight"]
    assert task is not None and task.status == "timeout_unknown"


def test_new_task_message_generates_ids() -> None:
    """`task_id` 与 `request_id` 在入口生成（ERR-002），且每次不同。"""
    first = new_task_message(
        conn_id=new_conn_id(),
        action="tcp_probe",
        params={"host": "10.0.0.10", "port": 443},
        heartbeat_interval_ms=30000,
        deadline_ms=1800000,
        stale_ttl_ms=65000,
    )
    second = new_task_message(
        conn_id=new_conn_id(),
        action="tcp_probe",
        params={"host": "10.0.0.10", "port": 443},
        heartbeat_interval_ms=30000,
        deadline_ms=1800000,
        stale_ttl_ms=65000,
    )
    assert first.task_id.startswith("task-")
    assert first.request_id.startswith("req-")
    assert first.task_id != second.task_id
    assert first.conn_id != second.conn_id


# ----------------------------------------------------------------- 读循环


class _ScriptedSocket:
    """按脚本吐帧的 socket：用完就抛，模拟对端关闭。"""

    def __init__(self, frames: list[dict[str, object]]) -> None:
        self._frames = list(frames)
        self.sent: list[dict[str, object]] = []

    def send_json(self, payload: object) -> None:
        self.sent.append(dict(payload))  # type: ignore[arg-type]

    def receive_json(self) -> dict[str, object]:
        if not self._frames:
            raise ConnectionError("peer closed")
        return self._frames.pop(0)


async def test_receive_loop_delivers_until_peer_closes(tasks_db: Path) -> None:
    """读循环：`ping` 回 `pong`、`result` 交付，对端关闭后正常退出并置 `closed`。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        socket = _ScriptedSocket(
            [
                {"type": "ping", "request_id": "req-ping"},
                {
                    "type": "result",
                    "request_id": "req-loop",
                    "task_id": "task-loop",
                    "outcome": "succeeded",
                    "data": {"connected": True},
                },
            ]
        )
        ws = ClientWs(socket=socket, waiter=waiter)  # type: ignore[arg-type]
        await waiter.prepare(
            task_id="task-loop",
            request_id="req-loop",
            action="tcp_probe",
            params={"host": "10.0.0.10", "port": 443},
        )
        await ws.receive_loop()
        outcome = await waiter.wait("task-loop", request_id="req-loop", timeout_seconds=1)
    finally:
        await writer.close()

    assert ws.closed, "读循环退出必须置 closed"
    assert any(item.get("type") == "pong" for item in socket.sent), "必须回 pong"
    assert outcome.arrived


async def test_receive_raw_does_not_dispatch(tasks_db: Path) -> None:
    """`receive_raw()` 只读不处理：调用方要看清帧类型再决定。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        socket = _ScriptedSocket([{"type": "peers", "devices": [{"device_id": "d1"}]}])
        ws = ClientWs(socket=socket, waiter=waiter)  # type: ignore[arg-type]
        frame = await ws.receive_raw()
    finally:
        await writer.close()

    assert frame["type"] == "peers"
    assert ws.peers == [], "receive_raw 不得触发 on_frame 的副作用"


async def test_peers_update_replaces_snapshot(tasks_db: Path) -> None:
    """`peers_update` 覆盖快照并刷新本地收到时刻（§5 第 3 条的 5 分钟判据靠它）。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        socket = _ScriptedSocket([])
        ws = ClientWs(socket=socket, waiter=TaskWaiter(store))  # type: ignore[arg-type]
        await ws.on_frame({"type": "peers", "devices": [{"device_id": "old"}]})
        first_at = ws.peers_received_at
        await ws.on_frame({"type": "peers_update", "devices": [{"device_id": "new"}]})
    finally:
        await writer.close()

    assert ws.peers == [{"device_id": "new"}]
    assert first_at is not None
    assert ws.peers_received_at is not None and ws.peers_received_at >= first_at


async def test_error_frame_is_logged_not_raised(tasks_db: Path) -> None:
    """`error` 帧不该让读循环炸掉。

    对不上任何在途任务时它只记日志（这里 `req-err` 没登记过）——**不影响连接**，
    也不会凭空造行。能对上的情况见下面 `test_d1_*`。
    """
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        ws = ClientWs(socket=_ScriptedSocket([]), waiter=waiter)  # type: ignore[arg-type]
        await ws.on_frame(
            {
                "type": "error",
                "request_id": "req-err",
                "error": {
                    "code": "E_INVALID_PARAMS",
                    "message": "参数不合法",
                    "retryable": False,
                    "source": "center",
                    "request_id": "req-err",
                },
            }
        )
        assert waiter.pending_count == 0
    finally:
        await writer.close()


async def test_d1_error_frame_routes_by_request_id_to_the_inflight_task(tasks_db: Path) -> None:
    """D-1 的接线点：读循环拿到 `error` 帧，用 `request_id` 找到任务并收敛。

    `error` 帧里没有 `task_id`（`03` §1.2 冻结的字段里没有它），只有 `request_id`；
    这里验的正是「靠反向索引对齐」这一段接线。
    """
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        await waiter.prepare(
            task_id="task-wire", request_id="req-wire", action="tcp_probe", params={"port": 1}
        )
        ws = ClientWs(socket=_ScriptedSocket([]), waiter=waiter)  # type: ignore[arg-type]
        pending = asyncio.create_task(
            waiter.wait("task-wire", request_id="req-wire", timeout_seconds=30)
        )
        await asyncio.sleep(0)
        await ws.on_frame(
            {
                "type": "error",
                "request_id": "req-wire",
                "error": {
                    "code": "E_TTL_EXCEED",
                    "message": "deadline_ms 超上限",
                    "retryable": False,
                    "source": "center",
                    "request_id": "req-wire",
                },
            }
        )
        outcome = await pending
    finally:
        await writer.close()

    assert outcome.error is not None
    assert outcome.error.code.value == "E_TTL_EXCEED", "本地必须拿到 center 给的那个码"
    assert outcome.error.retryable is False
    row = _local_row(tasks_db, "task-wire")
    assert row is not None
    assert row["status"] == "failed"
    assert row["status"] != "timeout_unknown"


async def test_d1_error_frame_with_malformed_body_does_not_break_the_loop(tasks_db: Path) -> None:
    """错误对象不合规（少了必填字段）：记日志、返回，不抛给读循环。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        waiter = TaskWaiter(store)
        await waiter.prepare(
            task_id="task-bad-err", request_id="req-bad", action="tcp_probe", params={}
        )
        ws = ClientWs(socket=_ScriptedSocket([]), waiter=waiter)  # type: ignore[arg-type]
        await ws.on_frame(
            {"type": "error", "request_id": "req-bad", "error": {"code": "E_INVALID_PARAMS"}}
        )
    finally:
        await writer.close()

    row = _local_row(tasks_db, "task-bad-err")
    assert row is not None
    assert row["status"] == "dispatched", "不合规的错误对象不得改写任务状态"


async def test_register_error_frame_carries_server_object(tasks_db: Path) -> None:
    """注册阶段收到 `error` 帧：原样带出服务端的错误对象，不重新包装成语义不同的码。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        server_error = {
            "code": "E_AUTH_UNAUTHORIZED",
            "message": "凭据无效",
            "retryable": False,
            "source": "center",
            "request_id": "req-reg",
        }
        socket = _ScriptedSocket(
            [{"type": "error", "request_id": "req-reg", "error": server_error}]
        )
        ws = ClientWs(socket=socket, waiter=TaskWaiter(store))  # type: ignore[arg-type]
        with pytest.raises(ClientConnectionError) as info:
            await ws.register(entity_id="e", secret="s", client_version="1.0.0")
    finally:
        await writer.close()

    assert info.value.error.code.value == "E_AUTH_UNAUTHORIZED"


async def test_register_with_malformed_error_frame_falls_back(tasks_db: Path) -> None:
    """服务端 `error` 帧不合规：降级成本地 `E_INTERNAL`，不让校验异常冒到调用方。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        socket = _ScriptedSocket(
            [{"type": "error", "request_id": "req-bad", "error": {"code": "NOT_A_CODE"}}]
        )
        ws = ClientWs(socket=socket, waiter=TaskWaiter(store))  # type: ignore[arg-type]
        with pytest.raises(ClientConnectionError) as info:
            await ws.register(entity_id="e", secret="s", client_version="1.0.0")
    finally:
        await writer.close()

    assert info.value.error.code.value == "E_INTERNAL"
    assert info.value.error.source.value == "local-client"


async def test_register_with_unexpected_frame_raises(tasks_db: Path) -> None:
    """注册后收到非 `registered` 的帧：明确失败，不把「注册没成」当成功继续跑。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        socket = _ScriptedSocket([{"type": "peers", "devices": []}])
        ws = ClientWs(socket=socket, waiter=TaskWaiter(store))  # type: ignore[arg-type]
        with pytest.raises(ClientConnectionError) as info:
            await ws.register(entity_id="e", secret="s", client_version="1.0.0")
    finally:
        await writer.close()

    assert info.value.error.code.value == "E_INTERNAL"


async def test_heartbeat_falls_back_when_server_omits_it(tasks_db: Path) -> None:
    """服务端没给 `heartbeat_interval_ms` 时用默认值，不把 None 当成 0。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        socket = _ScriptedSocket(
            [
                {
                    "type": "registered",
                    "request_id": "req-hb",
                    "ok": True,
                    "protocol": 1,
                    "server_time": "2026-11-12T00:00:00Z",
                }
            ]
        )
        ws = ClientWs(socket=socket, waiter=TaskWaiter(store))  # type: ignore[arg-type]
        await ws.register(entity_id="e", secret="s", client_version="1.0.0")
    finally:
        await writer.close()

    assert ws.heartbeat_interval_ms == DEFAULT_HEARTBEAT_MS


# ----------------------------------------------------------------- edge WS


def _edge_runner() -> EdgeRunner:
    """默认 edge runner：只登记 `tcp_probe`，双车道压到最小。"""
    return EdgeRunner(
        ActionRegistry({"tcp_probe": _probe_ok}), fast_lane=1, slow_lane=1, queue_size=2
    )


async def _probe_ok(task: TaskMessage, sink: object) -> ResultMessage:
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data={"connected": True, "latency_ms": 2},
    )


async def test_edge_register_and_receive_task(center: TestClient, creds: dict[str, str]) -> None:
    """edge 侧真实往返：注册成功、拿到服务端心跳间隔。"""
    runner = _edge_runner()
    await runner.start()
    try:
        with center.websocket_connect("/ws/v1/edge") as socket:
            ws = EdgeWs(socket=socket, runner=runner)
            frame = await ws.register(
                entity_id=creds["edge_id"],
                secret=creds["device_secret"],
                capabilities=["tcp_probe", "os=linux"],
                client_version="1.0.0",
            )
            assert frame["ok"] is True
            assert ws.heartbeat_interval_ms > 0
    finally:
        await runner.stop()


async def test_edge_answers_task_with_result(center: TestClient, creds: dict[str, str]) -> None:
    """收到 `task` 帧后必须回一帧 `result`，`task_id` 与 `request_id` 原样带回。"""
    runner = _edge_runner()
    await runner.start()

    class _OneShot:
        """吐一帧 `task`，然后把发出去的东西记下来。"""

        def __init__(self, task_frame: dict[str, object]) -> None:
            self._frames = [task_frame]
            self.sent: list[dict[str, object]] = []

        def send_json(self, payload: object) -> None:
            self.sent.append(dict(payload))  # type: ignore[arg-type]

        def receive_json(self) -> dict[str, object]:
            if not self._frames:
                raise ConnectionError("done")
            return self._frames.pop(0)

    task = new_task_message(
        conn_id=new_conn_id(),
        action="tcp_probe",
        params={"host": "10.0.0.10", "port": 443},
        heartbeat_interval_ms=0,
        deadline_ms=1800000,
        stale_ttl_ms=65000,
    )
    socket = _OneShot(task.model_dump(mode="json", exclude_none=True))
    try:
        ws = EdgeWs(socket=socket, runner=runner)  # type: ignore[arg-type]
        await ws.receive_loop()
    finally:
        await runner.stop()

    results = [item for item in socket.sent if item.get("type") == "result"]
    assert len(results) == 1
    assert results[0]["task_id"] == task.task_id
    assert results[0]["request_id"] == task.request_id
    assert results[0]["outcome"] == "succeeded"


async def test_edge_replies_pong_to_ping() -> None:
    """`05` §3.5：edge 收到 `ping` 必须回 `pong`（带 `ts`）。"""
    runner = _edge_runner()
    await runner.start()

    class _Quiet:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []

        def send_json(self, payload: object) -> None:
            self.sent.append(dict(payload))  # type: ignore[arg-type]

        def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该读")

    socket = _Quiet()
    try:
        ws = EdgeWs(socket=socket, runner=runner)  # type: ignore[arg-type]
        await ws.on_frame({"type": "ping", "request_id": "req-ping", "ts": "2026-11-12T00:00:00Z"})
    finally:
        await runner.stop()

    assert socket.sent and socket.sent[0]["type"] == "pong"
    assert socket.sent[0]["ts"]


async def test_edge_sends_true_secret_not_mask(center: TestClient, creds: dict[str, str]) -> None:
    """edge 注册帧里的 `secret` 也是真值而不是 `**********`。"""
    runner = _edge_runner()
    await runner.start()
    captured: list[dict[str, object]] = []

    class _Capture:
        def __init__(self, inner: WebSocketTestSession) -> None:
            self._inner = inner

        def send_json(self, payload: object) -> None:
            captured.append(dict(payload))  # type: ignore[arg-type]
            self._inner.send_json(payload)  # type: ignore[arg-type]

        def receive_json(self) -> dict[str, object]:
            return self._inner.receive_json()

    try:
        with center.websocket_connect("/ws/v1/edge") as socket:
            ws = EdgeWs(socket=_Capture(socket), runner=runner)  # type: ignore[arg-type]
            await ws.register(
                entity_id=creds["edge_id"],
                secret=creds["device_secret"],
                capabilities=["tcp_probe"],
                client_version="1.0.0",
            )
    finally:
        await runner.stop()

    assert captured[0]["secret"] == creds["device_secret"]
    assert captured[0]["role"] == "edge"


async def test_edge_progress_failure_does_not_break_execution() -> None:
    """进度上报失败（连接已断）只记日志，任务照常执行。"""
    runner = _edge_runner()
    await runner.start()

    class _Dead:
        def send_json(self, payload: object) -> None:
            raise ConnectionError("closed")

        def receive_json(self) -> dict[str, object]:
            raise ConnectionError("closed")

    try:
        ws = EdgeWs(socket=_Dead(), runner=runner)  # type: ignore[arg-type]
        await ws.send_progress(
            ProgressMessage(request_id="req-p", task_id="task-p", phase="running", elapsed_ms=1)
        )
    finally:
        await runner.stop()


async def test_edge_connect_request_invokes_callback() -> None:
    """`connect_request` 交给注入的回调；没有回调就静默（不崩、不回错帧）。"""
    runner = _edge_runner()
    await runner.start()
    seen: list[dict[str, object]] = []

    async def on_connect(frame: dict[str, object]) -> None:
        seen.append(frame)
        await ws.respond_connect(
            conn_id=str(frame["conn_id"]), request_id=str(frame["request_id"]), ok=True
        )

    class _Quiet:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []

        def send_json(self, payload: object) -> None:
            self.sent.append(dict(payload))  # type: ignore[arg-type]

        def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该读")

    socket = _Quiet()
    try:
        ws = EdgeWs(
            socket=socket,
            runner=runner,
            on_connect_request=on_connect,  # type: ignore[arg-type]
        )
        await ws.on_frame(
            {
                "type": "connect_request",
                "request_id": "req-c",
                "conn_id": "conn-1",
                "device_id": "dev-1",
                "purpose": "probe",
            }
        )
    finally:
        await runner.stop()

    assert len(seen) == 1
    responses = [item for item in socket.sent if item.get("type") == "connect_response"]
    assert len(responses) == 1
    assert responses[0]["conn_id"] == "conn-1"
    assert responses[0]["request_id"] == "req-c"
    assert responses[0]["ok"] is True


async def test_edge_control_frame_is_logged_only() -> None:
    """`control(cancel)` 只记日志：进程组终止属 P5-02，本轮无子进程可杀。"""
    runner = _edge_runner()
    await runner.start()

    class _Quiet:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []

        def send_json(self, payload: object) -> None:
            self.sent.append(dict(payload))  # type: ignore[arg-type]

        def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该读")

    socket = _Quiet()
    try:
        ws = EdgeWs(socket=socket, runner=runner)  # type: ignore[arg-type]
        await ws.on_frame({"type": "control", "request_id": "r", "task_id": "t", "op": "cancel"})
    finally:
        await runner.stop()

    assert socket.sent == [], "取消不该触发任何回帧（没有 result 也没执行）"


async def test_edge_register_error_frame_raises() -> None:
    """注册阶段收到 `error`：抛 `EdgeConnectionError` 并带出服务端错误对象。"""
    runner = _edge_runner()
    await runner.start()

    class _One:
        def __init__(self, frame: dict[str, object]) -> None:
            self._frame = frame

        def send_json(self, payload: object) -> None:
            return None

        def receive_json(self) -> dict[str, object]:
            return self._frame

    server_error = {
        "code": "E_AUTH_UNAUTHORIZED",
        "message": "凭据无效",
        "retryable": False,
        "source": "center",
        "request_id": "req-e",
    }
    try:
        ws = EdgeWs(
            socket=_One({"type": "error", "request_id": "req-e", "error": server_error}),  # type: ignore[arg-type]
            runner=runner,
        )
        with pytest.raises(EdgeConnectionError) as info:
            await ws.register(
                entity_id="dev-1", secret="s", capabilities=[], client_version="1.0.0"
            )
    finally:
        await runner.stop()

    assert info.value.error.code.value == "E_AUTH_UNAUTHORIZED"


async def test_edge_register_rejected_raises() -> None:
    """`registered(ok=false)`：抛错并带出原因，不当成功。"""
    runner = _edge_runner()
    await runner.start()

    class _One:
        def __init__(self, frame: dict[str, object]) -> None:
            self._frame = frame

        def send_json(self, payload: object) -> None:
            return None

        def receive_json(self) -> dict[str, object]:
            return self._frame

    failure = {
        "type": "registered",
        "request_id": "req-r",
        "ok": False,
        "protocol": 1,
        "server_time": "2026-11-12T00:00:00Z",
        "error": {
            "code": "E_DEVICE_RESET",
            "message": "需要重新申领",
            "retryable": False,
            "source": "center",
            "request_id": "req-r",
        },
    }
    try:
        ws = EdgeWs(socket=_One(failure), runner=runner)  # type: ignore[arg-type]
        with pytest.raises(EdgeConnectionError) as info:
            await ws.register(
                entity_id="dev-1", secret="s", capabilities=[], client_version="1.0.0"
            )
    finally:
        await runner.stop()

    assert info.value.error.code.value == "E_DEVICE_RESET"


async def test_edge_register_unexpected_frame_raises() -> None:
    """注册后收到非 `registered` 帧：明确失败。"""
    runner = _edge_runner()
    await runner.start()

    class _One:
        def send_json(self, payload: object) -> None:
            return None

        def receive_json(self) -> dict[str, object]:
            return {"type": "peers", "devices": []}

    try:
        ws = EdgeWs(socket=_One(), runner=runner)  # type: ignore[arg-type]
        with pytest.raises(EdgeConnectionError) as info:
            await ws.register(
                entity_id="dev-1", secret="s", capabilities=[], client_version="1.0.0"
            )
    finally:
        await runner.stop()

    assert info.value.error.code.value == "E_INTERNAL"


async def test_edge_supports_async_socket() -> None:
    """生产用 `websockets` 是协程 socket：异步 `send_json` / `receive_json` 也必须工作。"""
    runner = _edge_runner()
    await runner.start()

    class _AsyncOne:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []

        async def send_json(self, payload: object) -> None:
            self.sent.append(dict(payload))  # type: ignore[arg-type]

        async def receive_json(self) -> dict[str, object]:
            return {
                "type": "registered",
                "request_id": "req-a",
                "ok": True,
                "protocol": 1,
                "server_time": "2026-11-12T00:00:00Z",
                "heartbeat_interval_ms": 15000,
            }

    socket = _AsyncOne()
    try:
        ws = EdgeWs(socket=socket, runner=runner)  # type: ignore[arg-type]
        frame = await ws.register(
            entity_id="dev-1", secret="s", capabilities=[], client_version="1.0.0"
        )
    finally:
        await runner.stop()

    assert frame["ok"] is True
    assert ws.heartbeat_interval_ms == 15000
    assert socket.sent[0]["type"] == "register"


async def test_edge_error_frame_is_logged_not_raised() -> None:
    """`error` 帧只记日志，不让读循环崩掉。"""
    runner = _edge_runner()
    await runner.start()

    class _Quiet:
        def send_json(self, payload: object) -> None:
            return None

        def receive_json(self) -> dict[str, object]:
            raise AssertionError("不该读")

    try:
        ws = EdgeWs(socket=_Quiet(), runner=runner)  # type: ignore[arg-type]
        await ws.on_frame(
            {
                "type": "error",
                "request_id": "req-x",
                "error": {
                    "code": "E_INVALID_PARAMS",
                    "message": "参数不合法",
                    "retryable": False,
                    "source": "center",
                    "request_id": "req-x",
                },
            }
        )
    finally:
        await runner.stop()
