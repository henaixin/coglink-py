"""R7 / P7-03：`ljb_devices` 的快照必须由 `peers` / `peers_update` 帧驱动。

缺陷现场：`_refresh_snapshot()` 在注册帧后立刻执行，此时读循环还没收到 `peers`，
于是工具面拿到一份空快照并把 `fetched_at` 写成当前时刻 —— `{"devices":[],"stale":false}`，
Agent 无法区分「真的没有设备」和「还没拉到」。

三条判据：

1. 首份真实 `peers` 帧到达前，`stale` 必须是 `true`；
2. 帧到达后，工具面必须返回真实设备且 `stale=false`；
3. 空快照**不得**标成新鲜（`stale` 必须仍为 `true`）。
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

from coglink.client.runtime import ClientRuntime
from coglink.client.tasks import LocalTaskStore
from coglink.common.config import ClientConfig
from coglink.common.db import SingleWriter


class _ScriptedSocket:
    """最小的 socket 替身：只回放预置帧，并记录发出去的帧。"""

    def __init__(self, frames: list[dict[str, object]] | None = None) -> None:
        self._frames = deque(frames or [])
        self.sent: list[dict[str, object]] = []

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent.append(payload)

    async def receive_json(self) -> dict[str, object]:
        return self._frames.popleft()

    async def aclose(self) -> None:
        return None


def _config(tmp_path: Path) -> ClientConfig:
    return ClientConfig.model_validate(
        {
            "version": 1,
            "client": {"id": "client-r7-snapshot", "name": "r7"},
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/client",
                "api_url": "http://127.0.0.1:1/api/v1",
            },
            "credentials": {"token_store": "inline", "token": "test-token"},
            "knowledge": {
                "node_id": "client-r7-snapshot",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "logging": {"file": (tmp_path / "client.log").as_posix()},
        }
    )


async def _runtime(
    tmp_path: Path, socket: _ScriptedSocket
) -> tuple[ClientRuntime, SingleWriter]:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    database = LocalTaskStore.database(state)
    database.migrate()
    writer = SingleWriter(database, name="r7-snapshot")
    await writer.start()
    runtime = ClientRuntime(_config(tmp_path), socket=socket, writer=writer)  # type: ignore[arg-type]
    return runtime, writer


async def _close(runtime: ClientRuntime, writer: SingleWriter) -> None:
    await runtime.close()
    await writer.close()


def _device(device_id: str = "dev-real") -> dict[str, object]:
    return {
        "device_id": device_id,
        "name": "edge-real",
        "online": True,
        "os": "linux",
        "arch": "x86_64",
        "agent_version": "1.0.0",
        "capabilities": ["tcp_probe"],
        "last_seen": "2026-11-15T16:00:00.000Z",
        "registered_at": "2026-11-15T15:00:00.000Z",
    }


async def test_devices_is_stale_before_the_first_peers_frame(tmp_path: Path) -> None:
    """注册只收到 `registered`、还没收到 `peers`：不能拿空快照冒充新鲜数据。"""
    socket = _ScriptedSocket(
        [{"type": "registered", "ok": True, "heartbeat_interval_ms": 30_000}]
    )
    runtime, writer = await _runtime(tmp_path, socket)
    try:
        await runtime._register()
        result = await runtime.tools.ljb_devices(include_offline=True)
    finally:
        await _close(runtime, writer)

    assert result["devices"] == []
    assert result["total"] == 0
    assert result["stale"] is True, "首份真实快照到达前必须标记 stale"
    assert result["fetched_at"] is None


async def test_peers_frame_populates_devices_and_clears_stale(tmp_path: Path) -> None:
    """`peers` 帧到达即同步工具面：返回真实设备，且 `stale=false`。"""
    runtime, writer = await _runtime(tmp_path, _ScriptedSocket())
    try:
        await runtime._route({"type": "peers", "devices": [_device()]})
        result = await runtime.tools.ljb_devices(include_offline=True)
    finally:
        await _close(runtime, writer)

    assert result["total"] == 1
    assert result["stale"] is False
    devices = result["devices"]
    assert isinstance(devices, list)
    assert devices[0]["device_id"] == "dev-real"


async def test_peers_update_replaces_devices(tmp_path: Path) -> None:
    """后续 `peers_update` 也必须回灌工具面，而不是只更新 `ws` 内部状态。"""
    runtime, writer = await _runtime(tmp_path, _ScriptedSocket())
    try:
        await runtime._route({"type": "peers", "devices": [_device("dev-old")]})
        await runtime._route({"type": "peers_update", "devices": [_device("dev-new")]})
        result = await runtime.tools.ljb_devices(include_offline=True)
    finally:
        await _close(runtime, writer)

    devices = result["devices"]
    assert isinstance(devices, list)
    assert [item["device_id"] for item in devices] == ["dev-new"]


async def test_empty_snapshot_is_never_fresh(tmp_path: Path) -> None:
    """空快照即使刚收到也不能 `stale=false`——否则又回到「不知道为什么是空」。"""
    runtime, writer = await _runtime(tmp_path, _ScriptedSocket())
    try:
        await runtime._route({"type": "peers", "devices": []})
        result = await runtime.tools.ljb_devices()
    finally:
        await _close(runtime, writer)

    assert result["devices"] == []
    assert result["stale"] is True
