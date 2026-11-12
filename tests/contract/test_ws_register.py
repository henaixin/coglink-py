"""WS 信封、注册、ping/pong 与错误帧（`05` §一~§三；P1-04）。

本轮只允许 `register` / `registered` / `ping` / `pong` / `error` 五类有处理逻辑
（`specs/R1-P0P1.md` §3），所以这里也只验这五类；其余类型必须收到错误帧而不是被静默忽略。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient, WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now
from coglink.protocol.ws import MAX_MESSAGE_BYTES

CLIENT_ENDPOINT = "/ws/v1/client"
EDGE_ENDPOINT = "/ws/v1/edge"

RegisterFrame = Callable[..., dict[str, object]]


def _register(ws: WebSocketTestSession, frame: dict[str, object]) -> dict[str, object]:
    ws.send_json(frame)
    reply = ws.receive_json()
    assert isinstance(reply, dict)
    # R2 起 `role=client` 注册成功后，center 会紧接着下发一帧全量 `peers`（`05` §二）。
    # 这组 R1 用例只验 register / ping / 错误帧，把新帧读掉并断言形状，避免它被误当成
    # 后续那一帧。这是新增断言，不是放宽任何一条既有断言。
    if (
        frame.get("role") == "client"
        and reply.get("type") == "registered"
        and reply.get("ok") is True
    ):
        peers = ws.receive_json()
        assert isinstance(peers, dict)
        assert peers["type"] == "peers"
        assert isinstance(peers["devices"], list)
    return reply


def _expect_register_failure(
    ws: WebSocketTestSession, frame: dict[str, object], code: str
) -> dict[str, object]:
    """注册失败：`registered(ok=false)` + 随后关闭连接（`05` §3.2 的失败样例）。"""
    reply = _register(ws, frame)
    assert reply["type"] == "registered"
    assert reply["ok"] is False
    error = reply["error"]
    assert isinstance(error, dict)
    assert error["code"] == code
    with pytest.raises(WebSocketDisconnect) as info:
        ws.receive_json()
    assert info.value.code == 1008
    return error


def _expect_error_frame(ws: WebSocketTestSession, code: str) -> dict[str, object]:
    """已注册后的失败：`type=error` 帧，`error` 是同一个统一错误对象。"""
    reply = ws.receive_json()
    assert isinstance(reply, dict)
    assert reply["type"] == "error"
    error = reply["error"]
    assert isinstance(error, dict)
    assert error["code"] == code
    assert error["source"] == "center"
    assert error["retryable"] is False
    assert isinstance(error["request_id"], str) and error["request_id"]
    return error


def test_register_returns_registered(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """`05` §3.2 成功样例：ok=true、protocol=1、server_time 为 RFC 3339、带心跳间隔。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        frame = register_frame(
            role="client", entity_id=creds["client_id"], secret=creds["client_token"]
        )
        reply = _register(ws, frame)

    assert reply["type"] == "registered"
    assert reply["ok"] is True
    assert reply["protocol"] == 1
    assert reply["request_id"] == frame["request_id"]  # center 不改写 request_id（`05` §七.2）
    assert reply["heartbeat_interval_ms"] == 30000
    assert "error" not in reply  # 成功时不带 error 键（exclude_none）
    server_time = reply["server_time"]
    assert isinstance(server_time, str)
    assert server_time.endswith("Z")
    assert parse_rfc3339(server_time).tzinfo is not None


def test_register_updates_last_seen(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    last_seen_at: Callable[..., str | None],
) -> None:
    """`11` §3.2：`last_seen_at` 由 WS 注册与心跳刷新；配额淘汰的排序靠它。"""
    assert last_seen_at(role="edge", entity_id=creds["edge_id"]) is None

    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"]),
        )
        # 回执发出前必须已经落库，否则这里会读到 None。
        assert last_seen_at(role="edge", entity_id=creds["edge_id"]) is not None


def test_ping_refreshes_last_seen(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    last_seen_at: Callable[..., str | None],
    forward_db: Path,
) -> None:
    """`11` §3.2：`last_seen_at` 由「每次 WS 注册**与心跳**」刷新（R1-04）。

    注册时先把它写成一个明显早于现在的时间，再发一跳 ping：如果心跳不落库，这一列会一直
    停在注册时刻，长连接超过宽限期后会被配额淘汰当成「最久未连」的那台踢掉（S23）。
    """
    stale = to_rfc3339(utc_now() - timedelta(days=30))
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        conn.execute(
            "UPDATE principal SET last_seen_at = ? WHERE role = 'edge' AND entity_id = ?",
            (stale, creds["edge_id"]),
        )
    finally:
        conn.close()
    assert last_seen_at(role="edge", entity_id=creds["edge_id"]) == stale

    with center.websocket_connect(EDGE_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"]),
        )
        # 注册本身也会刷新：先把它按回 30 天前，才能把「心跳」这一条单独验出来。
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            conn.execute(
                "UPDATE principal SET last_seen_at = ? WHERE role = 'edge' AND entity_id = ?",
                (stale, creds["edge_id"]),
            )
        finally:
            conn.close()
        ws.send_json({"type": "ping", "request_id": "req-hb-1", "ts": "2026-11-11T09:00:00Z"})
        assert ws.receive_json()["type"] == "pong"
        # pong 之前就已经落库：收到 pong 意味着这一跳算数。
        refreshed = last_seen_at(role="edge", entity_id=creds["edge_id"])

    assert refreshed is not None
    assert refreshed != stale, "心跳必须刷新 last_seen_at"
    assert parse_rfc3339(refreshed) > parse_rfc3339(stale)


def test_ping_returns_pong_with_same_ts(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_json({"type": "ping", "request_id": "req-ping-1", "ts": "2026-11-11T06:00:00Z"})
        reply = ws.receive_json()

    assert reply == {"type": "pong", "request_id": "req-ping-1", "ts": "2026-11-11T06:00:00Z"}


def test_ping_without_ts_gets_error_frame_but_keeps_connection(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """缺必填字段：回错误帧而不是静默忽略（`05` §一.5），且单帧出错不掐断整条连接。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_json({"type": "ping", "request_id": "req-bad-1"})
        _expect_error_frame(ws, "E_INVALID_PARAMS")

        ws.send_json({"type": "ping", "request_id": "req-ping-2", "ts": "ts-2"})
        assert ws.receive_json()["type"] == "pong"


@pytest.mark.parametrize("frame_type", ["bogus", "task", "peers", "result"])
def test_known_but_unimplemented_or_unknown_type_gets_error_frame(
    center: TestClient,
    register_frame: RegisterFrame,
    creds: dict[str, str],
    frame_type: str,
) -> None:
    """未知类型与「已知但本轮不处理」的业务类型都必须回错误，不能被静默丢弃。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_json({"type": frame_type, "request_id": "req-x-1", "task_id": "task-1"})
        error = _expect_error_frame(ws, "E_INVALID_PARAMS")
        assert error["request_id"] == "req-x-1"
        details = error.get("details")
        assert isinstance(details, dict)
        assert details["type"] == frame_type


def test_malformed_json_gets_error_frame(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_text("{not json")
        _expect_error_frame(ws, "E_INVALID_PARAMS")
        ws.send_json({"type": "ping", "request_id": "req-ping-3", "ts": "ts-3"})
        assert ws.receive_json()["type"] == "pong"


def test_binary_frame_gets_error_frame(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """`05` §一.1：只接受 UTF-8 JSON 文本帧。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_bytes(b'{"type":"ping"}')
        _expect_error_frame(ws, "E_INVALID_PARAMS")


def test_register_with_extra_field_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        frame = register_frame(
            role="client",
            entity_id=creds["client_id"],
            secret=creds["client_token"],
            bogus_field="x",
        )
        error = _expect_register_failure(ws, frame, "E_INVALID_PARAMS")
        assert "bogus_field" in error["message"]


def test_register_without_required_field_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    frame = register_frame(
        role="client", entity_id=creds["client_id"], secret=creds["client_token"]
    )
    frame.pop("entity_id")
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        error = _expect_register_failure(ws, frame, "E_INVALID_PARAMS")
        assert "entity_id" in error["message"]


def test_protocol_version_mismatch_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """`05` §3.3：center 只接受 protocol=1，其他值返回 E_PROTOCOL_VERSION 并关闭连接。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        frame = register_frame(
            role="client", entity_id=creds["client_id"], secret=creds["client_token"], protocol=2
        )
        error = _expect_register_failure(ws, frame, "E_PROTOCOL_VERSION")
        assert error["details"] == {"expected": 1, "received": 2}


def test_first_frame_must_be_register(center: TestClient, creds: dict[str, str]) -> None:
    """`05` §一.2：连接建立后必须先 register，收到成功 registered 才能发别的。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_json({"type": "ping", "request_id": "req-early", "ts": "ts"})
        _expect_error_frame(ws, "E_INVALID_PARAMS")
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1008


def test_second_register_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    frame = register_frame(
        role="client", entity_id=creds["client_id"], secret=creds["client_token"]
    )
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        assert _register(ws, frame)["ok"] is True
        ws.send_json(frame)
        _expect_error_frame(ws, "E_INVALID_PARAMS")
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1008


def test_oversized_frame_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """`05` §一.7：普通消息上限 1 MiB，超限回 E_PAYLOAD_TOO_LARGE 并以 1009 关闭。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_text("x" * (MAX_MESSAGE_BYTES + 1))
        _expect_error_frame(ws, "E_PAYLOAD_TOO_LARGE")
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1009


def test_frame_exactly_at_limit_is_accepted(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """上限是「不超过」：恰好在 1 MiB 的帧必须照常处理，避免把边界写成 <。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        head = '{"type":"ping","request_id":"req-big","ts":"'
        tail = '"}'
        padding = MAX_MESSAGE_BYTES - len(head) - len(tail)
        frame = head + "t" * padding + tail
        assert len(frame.encode()) == MAX_MESSAGE_BYTES
        ws.send_text(frame)
        assert ws.receive_json()["type"] == "pong"


def test_first_frame_malformed_json_is_rejected(center: TestClient) -> None:
    """连注册都没完成就发坏帧：回错误帧并关连接（此时没有可继续的会话）。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_text("{oops")
        _expect_error_frame(ws, "E_INVALID_PARAMS")
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1008


def test_first_frame_must_be_json_object(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """`05` §一.1：一个帧一个完整对象；数组不是合法帧。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_text("[]")
        _expect_error_frame(ws, "E_INVALID_PARAMS")
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1008


def test_oversized_binary_frame_is_rejected(center: TestClient) -> None:
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        ws.send_bytes(b"x" * (MAX_MESSAGE_BYTES + 1))
        _expect_error_frame(ws, "E_PAYLOAD_TOO_LARGE")
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1009


def test_missing_request_id_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    """`05` §一.4：所有消息必须带 request_id，缺了不能替它编一个然后照常处理。"""
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        _register(
            ws,
            register_frame(
                role="client", entity_id=creds["client_id"], secret=creds["client_token"]
            ),
        )
        ws.send_json({"type": "ping", "ts": "ts-1"})
        error = _expect_error_frame(ws, "E_INVALID_PARAMS")
        assert "request_id" in error["message"]
        # 错误对象自身的 request_id 必须是格式正确的新 ID，不能是空串。
        assert str(error["request_id"]).startswith("req-")


def test_register_without_request_id_is_rejected(
    center: TestClient, register_frame: RegisterFrame, creds: dict[str, str]
) -> None:
    frame = register_frame(
        role="client", entity_id=creds["client_id"], secret=creds["client_token"]
    )
    frame.pop("request_id")
    with center.websocket_connect(CLIENT_ENDPOINT) as ws:
        error = _expect_register_failure(ws, frame, "E_INVALID_PARAMS")
        assert "request_id" in error["message"]
