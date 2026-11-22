"""本机会话的执行内核（P10-04a）。"""

from __future__ import annotations

import asyncio
from dataclasses import fields
from pathlib import Path

import pytest

from coglink.client.local_exec import LOCAL_DEVICE_ID, is_local, run_local
from coglink.client.mcp_server import LjbTools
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


# ------------------------------------------------------- P10-04b：接线（本机）


def test_local_connect_no_ws() -> None:
    """P10-013：`ljb_connect("local")` 一次都不碰远端连接通道。"""
    calls: list[tuple[object, ...]] = []

    async def fake_connect(
        conn_id: str, device_id: str, password: str, purpose: str
    ) -> dict[str, object]:
        calls.append((conn_id, device_id, password, purpose))
        return {"conn_id": conn_id}

    tools = LjbTools(connect_executor=fake_connect)
    result = asyncio.run(tools.ljb_connect(device_id="local"))

    assert result["ok"] is True
    assert "error" not in result
    assert result["device_id"] == "local"
    assert set(result["env"]) == {"os", "arch", "shell", "encoding"}  # type: ignore[arg-type]
    assert result["credential"] == {"source": "local", "persistent": True}
    # 「零 WS 帧」的实证：远端通道的调用计数为 0。
    assert calls == []


def test_local_call_uses_local_executor() -> None:
    remote_calls: list[tuple[object, ...]] = []

    async def fake_call(
        conn_id: str,
        action: str,
        args: dict[str, object],
        options: dict[str, object],
    ) -> dict[str, object]:
        remote_calls.append((conn_id, action, args, options))
        return {"ok": True, "source": "remote"}

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"from": "local-handler"},
        )

    tools = LjbTools(executor=fake_call, local_registry={"crip_call": handler})
    connect = asyncio.run(tools.ljb_connect("local"))
    result = asyncio.run(tools.ljb_call(action="crip_call", args={"target": "client"}))

    assert connect["device_id"] == "local"
    assert result["outcome"] == "succeeded"
    assert result["data"]["from"] == "local-handler"
    assert result["data"]["executed_on"] == "client"
    assert result["data"]["target_reason"] == "explicit"
    assert remote_calls == []


def test_explicit_edge_without_session_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """P10-014 前半：没有会话时不得悄悄落到本机执行。"""
    remote_calls: list[object] = []

    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("没有会话时不得调用 run_local")

    monkeypatch.setattr("coglink.client.mcp_server.run_local", boom)

    async def fake_call(
        conn_id: str,
        action: str,
        args: dict[str, object],
        options: dict[str, object],
    ) -> dict[str, object]:
        remote_calls.append(action)
        return {"ok": True}

    tools = LjbTools(executor=fake_call)
    result = asyncio.run(tools.ljb_call(action="crip_call", args={"target": "edge"}))

    assert bool(result) and result.get("ok") is not True
    assert remote_calls == []


# ------------------------------------------------------- P10-05：target 路由与护栏


def test_lost_session_does_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """P10-015：会话 LOST 时按原会话报错，本机与 executor 都不得被调用。"""
    remote_calls: list[object] = []

    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("会话 LOST 时不得调用 run_local")

    monkeypatch.setattr("coglink.client.mcp_server.run_local", boom)

    async def fake_call(*args: object, **kwargs: object) -> dict[str, object]:
        remote_calls.append(args)
        return {"ok": True}

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        raise AssertionError("会话 LOST 时不得进入本机 handler")

    table = SessionTable()
    table.open(conn_id="c-lost", device_id="dev-remote", device_name="远端")
    table.mark_ready("c-lost")
    table.mark_lost("c-lost")

    tools = LjbTools(sessions=table, executor=fake_call, local_registry={"crip_call": handler})
    result = asyncio.run(tools.ljb_call(action="crip_call", args={}))

    assert "E_SESSION_PEER_GONE" in str(result)
    assert bool(result) and result.get("ok") is not True
    assert remote_calls == []


def test_degraded_session_does_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """P10-015：会话 DEGRADED 时同样按原会话报错，本机与 executor 都不得被调用。"""
    remote_calls: list[object] = []
    local_calls: list[object] = []

    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("会话 DEGRADED 时不得调用 run_local")

    monkeypatch.setattr("coglink.client.mcp_server.run_local", boom)

    async def fake_call(*args: object, **kwargs: object) -> dict[str, object]:
        remote_calls.append(args)
        return {"ok": True}

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        local_calls.append(task)
        raise AssertionError("会话 DEGRADED 时不得进入本机 handler")

    table = SessionTable()
    table.open(conn_id="c-degraded", device_id="dev-remote", device_name="远端")
    table.mark_ready("c-degraded")
    table.mark_degraded("c-degraded")

    tools = LjbTools(sessions=table, executor=fake_call, local_registry={"crip_call": handler})
    result = asyncio.run(tools.ljb_call(action="crip_call", args={}))

    assert "E_SESSION_PEER_GONE" in str(result)
    assert bool(result) and result.get("ok") is not True
    assert local_calls == []
    assert remote_calls == []


def test_executed_on_present() -> None:
    """P10-016：本机两条路径与 edge 路径都要给出 executed_on / target_reason。"""

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"ok": True},
        )

    tools = LjbTools(local_registry={"crip_call": handler})
    asyncio.run(tools.ljb_connect("local"))
    explicit = asyncio.run(tools.ljb_call(action="crip_call", args={"target": "client"}))
    fallback = asyncio.run(
        LjbTools(local_registry={"crip_call": handler}).ljb_call(action="crip_call", args={})
    )

    async def fake_call(*args: object, **kwargs: object) -> dict[str, object]:
        # edge handler 不给 executed_on：收口处必须补。
        return {"task_id": "t-edge", "outcome": "succeeded", "data": {"status": 200}}

    table = SessionTable()
    table.open(conn_id="c-edge", device_id="dev-a", device_name="edge-01")
    table.mark_ready("c-edge")
    edge = asyncio.run(
        LjbTools(sessions=table, executor=fake_call).ljb_call(
            action="http_request", args={"method": "POST"}
        )
    )

    for result, executed_on, reason in (
        (explicit, "client", "explicit"),
        (fallback, "client", "no_session"),
        (edge, "edge", "active_session"),
    ):
        data = result["data"]
        assert isinstance(data, dict)
        assert data["executed_on"] == executed_on
        assert data["target_reason"] == reason


def test_default_get_rule_only_applies_to_crip_actions() -> None:
    """RC-10-02：缺省 target 的 GET 限制只针对 crip_call / crip_scan。"""

    async def fake_call(*args: object, **kwargs: object) -> dict[str, object]:
        return {"task_id": "t", "outcome": "succeeded", "data": {}}

    table = SessionTable()
    table.open(conn_id="c-edge", device_id="dev-a", device_name="edge-01")
    table.mark_ready("c-edge")
    tools = LjbTools(sessions=table, executor=fake_call)

    for method in ("get", "POST"):
        result = asyncio.run(tools.ljb_call(action="http_request", args={"method": method}))
        assert "E_INVALID_PARAMS" not in str(result)
        assert result.get("error") is None


def test_private_ip_hint() -> None:
    """P10-024：缺省回落本机且 base_url 为内网时，hint 要引导 ljb_connect。"""

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"ok": True},
        )

    tools = LjbTools(local_registry={"crip_call": handler})
    result = asyncio.run(
        tools.ljb_call(action="crip_call", args={"base_url": "http://172.19.11.152:8081"})
    )

    assert result["data"]["executed_on"] == "client"
    hint = result["data"]["hint"]
    assert isinstance(hint, str)
    assert "ljb_connect" in hint
    assert "设备码" in hint


def test_private_ip_hint_not_added_for_explicit_client() -> None:
    """RC-10-08：显式 target=client 时不加内网 hint。"""

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"ok": True},
        )

    tools = LjbTools(local_registry={"crip_call": handler})
    result = asyncio.run(
        tools.ljb_call(
            action="crip_call",
            args={"target": "client", "base_url": "http://172.19.11.152:8081"},
        )
    )

    assert result["data"]["executed_on"] == "client"
    assert "hint" not in result["data"]


def test_explicit_client_beats_remote_session() -> None:
    """target=client：即使有 ready 的远端会话，也强制本机执行。"""
    remote_calls: list[object] = []

    async def fake_call(*args: object, **kwargs: object) -> dict[str, object]:
        remote_calls.append(args)
        return {"ok": True}

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"ok": True},
        )

    table = SessionTable()
    table.open(conn_id="c-remote", device_id="dev-a", device_name="edge-01")
    table.mark_ready("c-remote")
    tools = LjbTools(sessions=table, executor=fake_call, local_registry={"crip_call": handler})

    result = asyncio.run(tools.ljb_call(action="crip_call", args={"target": "client"}))

    assert result["data"]["executed_on"] == "client"
    assert result["data"]["target_reason"] == "explicit"
    assert remote_calls == []


# ------------------------------------------------------- P10-014：会话异常族


def _call_edge_code(tools: LjbTools) -> str:
    result = asyncio.run(tools.ljb_call(action="tcp_probe", args={"target": "edge"}))
    return str(result["error"]["code"])  # type: ignore[index]


def _expired_code() -> str:
    """未就绪（connecting）的会话：`ljb_call` 按 E_SESSION_EXPIRED 拒绝。"""
    table = SessionTable()
    table.open(conn_id="c-exp", device_id="dev-a", device_name="edge-01")
    return _call_edge_code(LjbTools(sessions=table))


def _peer_gone_code() -> str:
    """会话转入 LOST：必须按原会话报 E_SESSION_PEER_GONE，不回落本机。"""
    table = SessionTable()
    table.open(conn_id="c-lost", device_id="dev-a", device_name="edge-01")
    table.mark_ready("c-lost")
    table.mark_lost("c-lost")
    return _call_edge_code(LjbTools(sessions=table))


def _foreign_code() -> str:
    """解析别的客户端的 conn_id：SessionTable.resolve 抛 E_SESSION_FOREIGN。"""
    from coglink.client.sessions import SessionError

    table = SessionTable()
    table.open(conn_id="c-mine", device_id="dev-a", device_name="edge-01")
    with pytest.raises(SessionError) as excinfo:
        table.resolve("c-someone-else")
    return excinfo.value.code_name


def _server_gone_code() -> str:
    """E_SESSION_SERVER_GONE 的**产生点在 center**（服务重启），本地造不出来；
    这里只验证该码能原样透传，不收敛成别的会话错误。"""
    from coglink.client.sessions import SessionError

    class GoneTable:
        def resolve(self, conn_id: str | None) -> object:
            del conn_id
            raise SessionError("E_SESSION_SERVER_GONE", "center 已重启")

    return _call_edge_code(LjbTools(sessions=GoneTable()))  # type: ignore[arg-type]


def test_session_expired() -> None:
    """P10-014 / E_SESSION_EXPIRED：真实机制（会话未就绪），不是替身硬抛。"""
    assert _expired_code() == "E_SESSION_EXPIRED"


def test_session_peer_gone() -> None:
    """P10-014 / E_SESSION_PEER_GONE：真实机制（state=LOST）。"""
    assert _peer_gone_code() == "E_SESSION_PEER_GONE"


def test_session_foreign() -> None:
    """P10-014 / E_SESSION_FOREIGN：真实机制（传别的客户端的 conn_id）。"""
    assert _foreign_code() == "E_SESSION_FOREIGN"


def test_session_server_gone_passes_through() -> None:
    """P10-014 / E_SESSION_SERVER_GONE：产生点在 center（服务重启语义），
    本地无法构造；仅断言该码经由 `ljb_call` 原样透传。"""
    assert _server_gone_code() == "E_SESSION_SERVER_GONE"


def test_session_error_family() -> None:
    """P10-014：四种会话异常互不相同，不得收敛成同一个码。"""
    from coglink.protocol.errors import ErrorCode

    codes = [_expired_code(), _peer_gone_code(), _foreign_code(), _server_gone_code()]
    assert len(set(codes)) == 4, codes
    for code in codes:
        assert code == ErrorCode(code).value


# ------------------------------------------- R10-01：缺省路由的适用范围（收窄）


def test_default_local_fallback_only_for_crip_actions() -> None:
    """R10-01：无会话的「缺省回落本机」只对 crip_call / crip_scan 生效。

    crip 两个 action 是本轮新增的、缺省 target 时的唯一受益者；其余 action
    （tcp_probe / exec / ssh_exec / http_request）必须完全沿用原有语义：
    没有会话就是 E_TASK_NOT_STARTED，**不许**悄悄落到本机。
    """
    seen: list[str] = []

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        seen.append(task.action)
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"from": "local-handler"},
        )

    tools = LjbTools(local_registry={"crip_call": handler, "tcp_probe": handler})

    crip = asyncio.run(
        tools.ljb_call(action="crip_call", args={"op": "login", "user": "u", "password": "p"})
    )

    assert crip["outcome"] == "succeeded"
    assert crip["data"]["executed_on"] == "client"
    assert crip["data"]["target_reason"] == "no_session"
    assert seen == ["crip_call"]

    probe = asyncio.run(tools.ljb_call(action="tcp_probe", args={"host": "127.0.0.1"}))

    assert "outcome" not in probe
    assert "E_TASK_NOT_STARTED" in str(probe["error"]["code"])
    assert "data" not in probe
    # 没有会话的 tcp_probe 绝不能落到本机执行。
    assert seen == ["crip_call"]


def test_default_local_fallback_works_without_registry() -> None:
    """R10-01：行为不依赖装配——local_registry=None 也不能抛异常或走 edge。"""
    edge_calls: list[tuple[object, ...]] = []

    async def fake_call(
        conn_id: str,
        action: str,
        args: dict[str, object],
        options: dict[str, object],
    ) -> dict[str, object]:
        edge_calls.append((conn_id, action, args, options))
        return {"ok": True, "source": "edge"}

    tools = LjbTools(executor=fake_call, local_registry=None)
    result = asyncio.run(
        tools.ljb_call(action="crip_call", args={"op": "login", "user": "u", "password": "p"})
    )

    assert result["outcome"] == "failed"
    assert "E_TASK_NOT_STARTED" in str(result["error"]["code"])
    assert result["data"] is None
    assert edge_calls == []


class _FakeSessions:
    def __init__(self, session: Session | None) -> None:
        self._session = session

    def resolve(self, conn_id: str | None) -> Session | None:
        return self._session

    def touch(self, conn_id: str) -> None:
        return None


def test_target_passed_through_to_action() -> None:
    """R11：target 用于路由后必须原样随 params 下发给 action（本机 + edge）。"""
    seen: list[dict[str, object]] = []

    async def local_handler(task: object, sink: object) -> ResultMessage:
        seen.append(dict(task.params))  # type: ignore[attr-defined]
        return ResultMessage(
            request_id=task.request_id,  # type: ignore[attr-defined]
            task_id=task.task_id,  # type: ignore[attr-defined]
            outcome=TaskOutcome.SUCCEEDED,
            data={},
        )

    local_tools = LjbTools(local_registry={"crip_call": local_handler})
    local_tools.sessions = _FakeSessions(None)  # type: ignore[assignment]
    asyncio.run(
        local_tools.ljb_call(
            action="crip_call",
            args={"op": "upload", "target": "client", "local_path": "/tmp/a.bin"},
        )
    )
    assert seen and seen[-1]["target"] == "client"

    edge_seen: list[dict[str, object]] = []

    async def fake_edge(
        conn_id: str, action: str, args: dict[str, object], options: dict[str, object]
    ) -> dict[str, object]:
        edge_seen.append(args)
        return {"data": {}}

    remote = Session(
        conn_id="c1",
        device_id="dev-remote",
        device_name="remote",
        purpose="crip",
        state=SessionState.READY,
        connected_at=0.0,
        last_activity_at=0.0,
    )
    edge_tools = LjbTools(executor=fake_edge, local_registry=None)
    edge_tools.sessions = _FakeSessions(remote)  # type: ignore[assignment]
    asyncio.run(
        edge_tools.ljb_call(
            action="crip_call",
            args={"op": "upload", "target": "edge", "local_path": "/tmp/a.bin"},
        )
    )
    assert edge_seen and edge_seen[-1]["target"] == "edge"


# --- P6 第3批: target=edge 无会话不得回落本机 --------------------------------


def test_write_edge_without_session_fails() -> None:
    """P11-009: READY 本机会话 + target=edge -> E_SESSION_EXPIRED，不回落本机。"""
    seen: list[str] = []

    async def local_handler(task: TaskMessage, sink: object) -> ResultMessage:
        seen.append(task.action)
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.SUCCEEDED,
            data={"from": "local"},
        )

    table = SessionTable()
    table.open_local()
    tools = LjbTools(local_registry={"crip_call": local_handler})
    tools.sessions = table

    result = asyncio.run(
        tools.ljb_call(
            action="crip_call",
            args={
                "op": "call",
                "method": "PUT",
                "path": "/usm/camera/change",
                "target": "edge",
            },
        )
    )

    assert seen == []
    assert "error" in result
    assert "E_SESSION_EXPIRED" in str(result["error"])
    assert result.get("outcome") != "succeeded"


def test_serial_runs_on_local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """P12-020 / MF-1：本机会话 + target=client，白名单取自 ClientConfig。"""
    from types import SimpleNamespace

    from coglink.actions import serial_exec
    from coglink.client.runtime import ClientRuntime
    from coglink.client.tasks import LocalTaskStore
    from coglink.common.config import ClientConfig
    from coglink.common.db import SingleWriter

    class FakePort:
        def __init__(self) -> None:
            self._sent = False

        @property
        def in_waiting(self) -> int:
            return 0

        def read(self, size: int) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return b"OK\r\n"

        def write(self, data: bytes) -> int:
            return len(data)

        def close(self) -> None:
            return None

    class FakeSerialModule:
        tools = SimpleNamespace(list_ports=SimpleNamespace(comports=lambda: []))

        @staticmethod
        def Serial(**kwargs: object) -> FakePort:
            return FakePort()

    config = ClientConfig.model_validate(
        {
            "version": 1,
            "client": {"id": "client-serial", "name": "serial"},
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/client",
                "api_url": "http://127.0.0.1:1/api/v1",
            },
            "credentials": {"token_store": "inline", "token": "test-token"},
            "knowledge": {
                "node_id": "client-serial",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "logging": {"file": (tmp_path / "client.log").as_posix()},
            "serial": {"allow": ["/dev/ttyUSB*"], "max_read_bytes": 1024},
        }
    )
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: FakeSerialModule)

    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    database = LocalTaskStore.database(state)
    database.migrate()
    writer = SingleWriter(database, name="client-serial-test")
    runtime = ClientRuntime(config, socket=None, writer=writer)

    async def _scenario() -> dict[str, object]:
        await writer.start()
        try:
            await runtime.start()
            await runtime.tools.ljb_connect("local")
            return await runtime.tools.ljb_call(
                action="serial_exec",
                args={"op": "exec", "port": "/dev/ttyUSB0", "target": "client"},
            )
        finally:
            await runtime.close()
            await writer.close()

    result = asyncio.run(_scenario())

    assert result["outcome"] == "succeeded"
    assert result["data"]["executed_on"] == "client"
    assert result["data"]["rx_hex"] == "4f 4b 0d 0a"


def test_serial_allow_from_executor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """P12-029：白名单取自执行端 ClientConfig，任务入参无法绕过。"""
    from types import SimpleNamespace

    from coglink.actions import serial_exec
    from coglink.client.runtime import ClientRuntime
    from coglink.client.tasks import LocalTaskStore
    from coglink.common.config import ClientConfig
    from coglink.common.db import SingleWriter

    opened: list[str] = []

    class RefusingSerialModule:
        tools = SimpleNamespace(list_ports=SimpleNamespace(comports=lambda: []))

        @staticmethod
        def Serial(**kwargs: object) -> object:
            opened.append(str(kwargs["port"]))
            raise AssertionError("白名单外端口不应被打开")

    config = ClientConfig.model_validate(
        {
            "version": 1,
            "client": {"id": "client-serial", "name": "serial"},
            "center": {
                "ws_url": "ws://127.0.0.1:1/ws/v1/client",
                "api_url": "http://127.0.0.1:1/api/v1",
            },
            "credentials": {"token_store": "inline", "token": "test-token"},
            "knowledge": {
                "node_id": "client-serial",
                "state_dir": (tmp_path / "state").as_posix(),
            },
            "logging": {"file": (tmp_path / "client.log").as_posix()},
            "serial": {"allow": ["/dev/ttyS*"], "max_read_bytes": 1024},
        }
    )
    monkeypatch.setattr(serial_exec, "load_pyserial", lambda: RefusingSerialModule)

    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    database = LocalTaskStore.database(state)
    database.migrate()
    writer = SingleWriter(database, name="client-serial-allow-test")
    runtime = ClientRuntime(config, socket=None, writer=writer)

    async def _call(args: dict[str, object]) -> dict[str, object]:
        return await runtime.tools.ljb_call(action="serial_exec", args=args)

    async def _scenario() -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        await writer.start()
        try:
            await runtime.start()
            await runtime.tools.ljb_connect("local")
            # ① 白名单外的端口 → 拒，且没打开
            denied = await _call({"op": "exec", "port": "/dev/ttyUSB0", "target": "client"})
            # ② 任务入参自带 allow 也不能绕过执行端配置
            bypass = await _call(
                {
                    "op": "exec",
                    "port": "/dev/ttyUSB0",
                    "target": "client",
                    "allow": ["/dev/ttyUSB*"],
                }
            )
            # ③ 白名单内的端口 → 放行（不打开、只到解析层即返回 succeeded 或后续错误）
            allowed = await _call({"op": "list", "target": "client", "allow": ["/dev/ttyUSB*"]})
            return denied, bypass, allowed
        finally:
            await runtime.close()
            await writer.close()

    denied, bypass, allowed = asyncio.run(_scenario())

    # ① 执行端白名单（/dev/ttyS*）不含 /dev/ttyUSB0 → 拒
    assert "E_INVALID_PARAMS" in str(denied)
    # ② 入参 allow 不生效 → 同样拒
    assert "E_INVALID_PARAMS" in str(bypass)
    # ③ 执行端配置生效：list 只枚举，返回 succeeded
    assert "succeeded" in str(allowed) or "SUCCEEDED" in str(allowed)
    # 三次调用都没有真正打开端口
    assert opened == []


# --- R18-B2: 本机 source 与参数校验先于门禁 ---------------------------------


def test_local_error_source_is_local_client() -> None:
    """R18-B2 ①②：本机执行的错误 source 必须是 local-client，data 执行位也改写。"""
    from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource

    async def handler(task: TaskMessage, sink: object) -> ResultMessage:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            data={"executed_on": "edge", "authenticated": False},
            error=ErrorObject(
                code=ErrorCode.E_INVALID_PARAMS,
                message="crip_call 参数非法：op 必填",
                retryable=False,
                source=ErrorSource.EDGE_AGENT,
                request_id=task.request_id,
            ),
        )

    tools = LjbTools(local_registry={"crip_call": handler})
    result = asyncio.run(tools.ljb_call(action="crip_call", args={}))

    assert result["error"]["source"] == "local-client"
    assert result["data"]["executed_on"] == "client"
    assert result["data"]["target_reason"] == "no_session"


def test_edge_error_source_is_not_rewritten() -> None:
    """R18-B2 ③：edge 转发回来的错误保持 edge-agent。"""

    async def fake_call(
        conn_id: str, action: str, args: dict[str, object], options: dict[str, object]
    ) -> dict[str, object]:
        return {
            "request_id": "req-1",
            "task_id": "task-1",
            "outcome": "failed",
            "data": None,
            "error": {
                "code": "E_INVALID_PARAMS",
                "message": "edge 侧拒绝",
                "retryable": False,
                "source": "edge-agent",
                "request_id": "req-1",
            },
        }

    table = SessionTable()
    table.open(conn_id="c-edge", device_id="dev-a", device_name="edge-01")
    table.mark_ready("c-edge")
    tools = LjbTools(sessions=table, executor=fake_call)

    result = asyncio.run(tools.ljb_call(action="http_request", args={"method": "GET"}))

    assert result["error"]["source"] == "edge-agent"


def test_deadline_bounds_validated_before_session_gate() -> None:
    """R18-B2 ④⑤⑥：无会话也先看到参数错误；合法上界仍走门禁。"""
    tools = LjbTools()

    negative = asyncio.run(
        tools.ljb_call(action="exec", args={"command": "echo hi"}, deadline_ms=-1)
    )
    assert negative["error"]["code"] == "E_INVALID_PARAMS"
    assert "deadline_ms" in negative["error"]["message"]

    too_big = asyncio.run(
        tools.ljb_call(action="exec", args={"command": "echo hi"}, deadline_ms=1_800_001)
    )
    assert too_big["error"]["code"] == "E_TTL_EXCEED"
    assert "1800000" in too_big["error"]["message"]

    upper = asyncio.run(
        tools.ljb_call(action="exec", args={"command": "echo hi"}, deadline_ms=1_800_000)
    )
    assert upper["error"]["code"] == "E_TASK_NOT_STARTED"


def test_serial_params_validated_before_session_gate() -> None:
    """R18-B2 ⑦⑧：serial_exec 的空参数/缺 port 先回 E_INVALID_PARAMS，不抛 KeyError。"""
    tools = LjbTools()

    empty = asyncio.run(tools.ljb_call(action="serial_exec", args={}))
    assert empty["error"]["code"] == "E_INVALID_PARAMS"
    assert "serial_exec" in empty["error"]["message"]

    missing_port = asyncio.run(
        tools.ljb_call(action="serial_exec", args={"op": "exec", "target": "client"})
    )
    assert missing_port["error"]["code"] == "E_INVALID_PARAMS"
    assert "port" in missing_port["error"]["message"]
