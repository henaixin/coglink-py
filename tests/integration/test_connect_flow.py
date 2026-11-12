"""P2-01：center forward 的连接注册、设备列表与 connect 往返。

全部走真实 FastAPI app + 真实 WS 协议栈（TestClient），不注入假的中心端。

覆盖 `specs/R2-P2.md` §2 的 TASK-011（本轮判定的三个分句）与 §1 的
「`peers` / `peers_update` 下发、`connect_request` → edge → `connect_response` 往返、
`conn_id` 归属与重复 conn」。

冻结口径：
- `peers` 帧不带 `fetched_at`（§5 第 3 条：本地计时、不进协议）；
- `connect_response` 不加 `env`、不加任何字段（§3：不新增 WS 字段/类型）；
- 「被占用」返回 `E_SESSION_FOREIGN`（§5 第 9 条）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest
from starlette.testclient import TestClient, WebSocketTestSession

from coglink.common.ids import new_conn_id, new_request_id
from coglink.protocol.ws import ConnectResponseMessage, WsMessageType

CLIENT_PATH = "/ws/v1/client"
EDGE_PATH = "/ws/v1/edge"


@contextmanager
def _open_client(
    client: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    *,
    entity_id: str,
    secret: str,
) -> Iterator[tuple[WebSocketTestSession, dict[str, object]]]:
    """注册一条 client 连接，并把注册后 center 主动下发的 `peers` 快照读出来。"""
    with client.websocket_connect(CLIENT_PATH) as ws:
        ws.send_json(ws_frame(role="client", entity_id=entity_id, secret=secret))
        registered = ws.receive_json()
        assert registered["type"] == "registered", registered
        assert registered["ok"] is True, registered
        peers = ws.receive_json()
        assert peers["type"] == "peers", peers
        yield ws, peers


@contextmanager
def _open_edge(
    client: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    *,
    entity_id: str,
    secret: str,
    capabilities: list[str] | None = None,
) -> Iterator[WebSocketTestSession]:
    """注册一条 edge 连接。edge 上线会触发 center 向所有 client 下发 `peers_update`。"""
    with client.websocket_connect(EDGE_PATH) as ws:
        frame = ws_frame(role="edge", entity_id=entity_id, secret=secret, capabilities=capabilities)
        ws.send_json(frame)
        registered = ws.receive_json()
        assert registered["type"] == "registered", registered
        assert registered["ok"] is True, registered
        yield ws


def _connect_request(
    ws: WebSocketTestSession, *, conn_id: str, device_id: str, password: str
) -> str:
    request_id = new_request_id()
    ws.send_json(
        {
            "type": "connect_request",
            "request_id": request_id,
            "conn_id": conn_id,
            "device_id": device_id,
            "password": password,
            "purpose": "排查",
        }
    )
    return request_id


def _error_of(reply: dict[str, object]) -> str:
    assert reply["ok"] is False, reply
    error = reply["error"]
    assert isinstance(error, dict), reply
    return str(error["code"])


def test_client_receives_peers_snapshot_on_register(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """注册成功即下发全量 `peers`，字段来自 `principal`，`fetched_at` 不进协议。"""
    with _open_client(
        center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
    ) as (_, peers):
        assert "fetched_at" not in peers, "§5 第 3 条：fetched_at 由本地时钟比较，不进 peers 帧"
        devices = peers["devices"]
        assert isinstance(devices, list)
        match = [item for item in devices if item.get("device_id") == creds["edge_id"]]
        assert len(match) == 1, devices
        device = match[0]
        assert device["online"] is False
        assert device["name"] is not None
        assert "capabilities" in device
        assert "shell" not in device and "encoding" not in device


def test_peers_update_when_edge_comes_online(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """edge 上线后，已在线的 client 收到 `peers_update` 且该设备 `online=true`。"""
    with (
        _open_client(
            center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
        ) as (cws, _),
        _open_edge(
            center,
            ws_frame,
            entity_id=creds["edge_id"],
            secret=creds["device_secret"],
            capabilities=["tcp_probe", "os=linux", "arch=x86_64", "agent_version=1.0.0"],
        ),
    ):
        update = cws.receive_json()
        assert update["type"] == "peers_update", update
        match = [item for item in update["devices"] if item.get("device_id") == creds["edge_id"]]
        assert len(match) == 1, update["devices"]
        assert match[0]["online"] is True
        assert match[0]["os"] == "linux"
        assert match[0]["arch"] == "x86_64"
        assert match[0]["agent_version"] == "1.0.0"


def test_connect_request_roundtrip_and_conn_id_binding(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """`connect_request` 原样转发给 edge，`connect_response` 回给发起方；不加字段。"""
    with (
        _open_client(
            center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
        ) as (cws, _),
        _open_edge(
            center, ws_frame, entity_id=creds["edge_id"], secret=creds["device_secret"]
        ) as ews,
    ):
        assert cws.receive_json()["type"] == "peers_update"
        conn_id = new_conn_id()
        request_id = _connect_request(
            cws, conn_id=conn_id, device_id=creds["edge_id"], password=creds["device_secret"]
        )

        forwarded = ews.receive_json()
        assert forwarded["type"] == "connect_request"
        assert forwarded["conn_id"] == conn_id
        assert forwarded["device_id"] == creds["edge_id"]
        assert forwarded["password"] == creds["device_secret"], "密码原样转发给 edge 校验"
        assert forwarded["purpose"] == "排查"

        ews.send_json(
            {
                "type": "connect_response",
                "request_id": request_id,
                "conn_id": conn_id,
                "ok": True,
            }
        )
        reply = cws.receive_json()
        assert reply["type"] == "connect_response"
        assert reply["conn_id"] == conn_id
        assert reply["ok"] is True
        assert reply["request_id"] == request_id, "request_id 全链路透传"
        assert set(reply) == {"type", "request_id", "conn_id", "ok"}, (
            "§3：不得给 connect_response 加字段（尤其 env）"
        )


def test_connect_failure_is_propagated_as_error_object(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """edge 回 `ok=false` 时 center 原样把统一错误对象转给 client（错误密码由 edge 判）。"""
    with (
        _open_client(
            center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
        ) as (cws, _),
        _open_edge(
            center, ws_frame, entity_id=creds["edge_id"], secret=creds["device_secret"]
        ) as ews,
    ):
        assert cws.receive_json()["type"] == "peers_update"
        conn_id = new_conn_id()
        request_id = _connect_request(
            cws, conn_id=conn_id, device_id=creds["edge_id"], password="wrong-password"
        )
        assert ews.receive_json()["type"] == "connect_request"
        ews.send_json(
            {
                "type": "connect_response",
                "request_id": request_id,
                "conn_id": conn_id,
                "ok": False,
                "error": {
                    "code": "E_AUTH_UNAUTHORIZED",
                    "message": "会话密码不正确",
                    "retryable": False,
                    "source": "edge-agent",
                    "request_id": request_id,
                },
            }
        )
        reply = cws.receive_json()
        assert reply["ok"] is False
        assert _error_of(reply) == "E_AUTH_UNAUTHORIZED"
        assert reply["error"]["retryable"] is False
        assert reply["error"]["source"] == "edge-agent"


def test_connect_rejects_unknown_device(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """设备不存在：center 直接回 `E_DEVICE_NOT_FOUND`，不惊动 edge。"""
    with _open_client(
        center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
    ) as (cws, _):
        conn_id = new_conn_id()
        _connect_request(cws, conn_id=conn_id, device_id="dev-not-registered", password="x")
        reply = cws.receive_json()
        assert reply["type"] == "connect_response"
        assert _error_of(reply) == "E_DEVICE_NOT_FOUND"


def test_connect_rejects_offline_device(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """设备存在但不在线：center 回 `E_DEVICE_OFFLINE`（可重试）。"""
    with _open_client(
        center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
    ) as (cws, _):
        conn_id = new_conn_id()
        _connect_request(
            cws, conn_id=conn_id, device_id=creds["edge_id"], password=creds["device_secret"]
        )
        reply = cws.receive_json()
        assert reply["type"] == "connect_response"
        assert _error_of(reply) == "E_DEVICE_OFFLINE"
        assert reply["error"]["retryable"] is True


def test_task_011_foreign_session(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
    second_client: str,
) -> None:
    """TASK-011「被占用」：别的 client 复用同一个 `conn_id` → `E_SESSION_FOREIGN`。"""
    with (
        _open_client(
            center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
        ) as (cws, _),
        _open_edge(
            center, ws_frame, entity_id=creds["edge_id"], secret=creds["device_secret"]
        ) as ews,
    ):
        assert cws.receive_json()["type"] == "peers_update"
        conn_id = new_conn_id()
        request_id = _connect_request(
            cws, conn_id=conn_id, device_id=creds["edge_id"], password=creds["device_secret"]
        )
        assert ews.receive_json()["type"] == "connect_request"
        ews.send_json(
            {
                "type": "connect_response",
                "request_id": request_id,
                "conn_id": conn_id,
                "ok": True,
            }
        )
        assert cws.receive_json()["ok"] is True

        with _open_client(
            center, ws_frame, entity_id=second_client, secret=creds["client_token"]
        ) as (other, _):
            _connect_request(
                other,
                conn_id=conn_id,
                device_id=creds["edge_id"],
                password=creds["device_secret"],
            )
            reply = other.receive_json()
            assert reply["type"] == "connect_response"
            assert _error_of(reply) == "E_SESSION_FOREIGN"
            assert reply["error"]["retryable"] is False


def test_task_011_expired_session(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TASK-011「会话过期」：空闲超过 30 分钟的 `conn_id` → `E_SESSION_EXPIRED`。"""
    with (
        _open_client(
            center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
        ) as (cws, _),
        _open_edge(
            center, ws_frame, entity_id=creds["edge_id"], secret=creds["device_secret"]
        ) as ews,
    ):
        assert cws.receive_json()["type"] == "peers_update"
        conn_id = new_conn_id()
        request_id = _connect_request(
            cws, conn_id=conn_id, device_id=creds["edge_id"], password=creds["device_secret"]
        )
        assert ews.receive_json()["type"] == "connect_request"
        ews.send_json(
            {
                "type": "connect_response",
                "request_id": request_id,
                "conn_id": conn_id,
                "ok": True,
            }
        )
        assert cws.receive_json()["ok"] is True

        # 把中心端时钟往前拨 31 分钟，超过 `05` §4.1 的 30 分钟空闲上限。
        from datetime import timedelta

        from coglink.center.forward import hub
        from coglink.common.time import utc_now

        shifted = utc_now() + timedelta(minutes=31)
        monkeypatch.setattr(hub, "utc_now", lambda: shifted)

        _connect_request(
            cws, conn_id=conn_id, device_id=creds["edge_id"], password=creds["device_secret"]
        )
        reply = cws.receive_json()
        assert reply["type"] == "connect_response"
        assert _error_of(reply) == "E_SESSION_EXPIRED"


def test_task_011_peer_gone(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
) -> None:
    """TASK-011「对端断开」：pending 中的会话因 edge 掉线 → `E_SESSION_PEER_GONE`。"""
    with _open_client(
        center, ws_frame, entity_id=creds["client_id"], secret=creds["client_token"]
    ) as (cws, _):
        with _open_edge(
            center, ws_frame, entity_id=creds["edge_id"], secret=creds["device_secret"]
        ) as ews:
            assert cws.receive_json()["type"] == "peers_update"
            conn_id = new_conn_id()
            _connect_request(
                cws, conn_id=conn_id, device_id=creds["edge_id"], password=creds["device_secret"]
            )
            assert ews.receive_json()["type"] == "connect_request"
        # edge 连接关闭 → center 的 on_offline 把 pending 会话判为对端断开。
        reply = cws.receive_json()
        assert reply["type"] == "connect_response"
        assert _error_of(reply) == "E_SESSION_PEER_GONE"


def test_protocol_surface_is_not_extended() -> None:
    """§3 硬约束：14 个消息类型不增，`connect_response` 不新增字段。"""
    assert len(WsMessageType) == 14
    assert set(ConnectResponseMessage.model_fields) == {
        "type",
        "request_id",
        "conn_id",
        "ok",
        "error",
    }
