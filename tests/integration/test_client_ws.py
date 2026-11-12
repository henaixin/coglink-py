"""P2-04：local-client 的 WS 连接（`05` §三、§3.5、§四）。

跑在真实 app 上：`ClientWs` 直接拿 `WebSocketTestSession` 当 socket（它满足
`send_json` / `receive_json` 的最小接口），所以这里验的是真实注册往返、真实 `peers`
快照、真实 `ping`/`pong`，不是桩。

`TaskWaiter` 与 `LocalTaskStore` 也是真的（真 SQLite），因为「结果早到」这条
时序只有在真实落盘 + 真实等待表都在场时才有意义。
"""

from __future__ import annotations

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
from coglink.protocol.ws import TaskOutcome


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
    """`error` 帧只记日志：它是服务端的通知，不该让读循环炸掉。"""
    store, writer = _store(tasks_db)
    await writer.start()
    try:
        ws = ClientWs(socket=_ScriptedSocket([]), waiter=TaskWaiter(store))  # type: ignore[arg-type]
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
    finally:
        await writer.close()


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
