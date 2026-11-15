"""P2-02：center 侧任务状态机与持久化（`11` §4.1、`05` §四/§五）。

全部走真实 FastAPI app + 真实 WS 协议栈 + 真实 SQLite（不 mock 中心端）。
覆盖 `specs/R2-P2.md` §2 的 TASK-016a / 017 / 018，以及 `10` §四 的
TASK-001（下发前失败）、TASK-014（并发，见 test_task_concurrency.py）的中心侧分句。

冻结口径：
- 8 个 status 只按 `11` §4.1 的图迁移，终态只写一次（`05` 之外无迁移）；
- `E_TASK_UNKNOWN` / `timeout_unknown` 永不自动重试（`RETRYABLE` 码表为 False）；
- `status` 与 `error_code` 允许不一致：前者是结局、后者是原因（§5 第 10 条）；
- 取消只记 `cancel_requested_at`，终态由 edge 结果或 P2-03 watchdog 决定；
- `E_TTL_EXCEED` 上限 = `tasks.deadline_ms` 默认值 1800000（§5 第 4 条）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient, WebSocketTestSession

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.protocol.errors import RETRYABLE, ErrorCode

CLIENT_PATH = "/ws/v1/client"

DEFAULT_PARAMS: dict[str, object] = {"host": "10.0.0.20", "port": 443, "timeout_ms": 2000}


def _send_task(
    cws: WebSocketTestSession,
    *,
    conn_id: str,
    action: str = "tcp_probe",
    params: dict[str, object] | None = None,
    deadline_ms: int = 1_800_000,
    task_id: str | None = None,
) -> tuple[str, str]:
    resolved = task_id or new_task_id()
    request_id = new_request_id()
    cws.send_json(
        {
            "type": "task",
            "request_id": request_id,
            "task_id": resolved,
            "conn_id": conn_id,
            "action": action,
            "params": params if params is not None else DEFAULT_PARAMS,
            "heartbeat_interval_ms": 30_000,
            "deadline_ms": deadline_ms,
            "stale_ttl_ms": 65_000,
        }
    )
    return resolved, request_id


def _row(forward_db: Path, task_id: str) -> dict[str, Any] | None:
    conn = sqlite3.connect(forward_db)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("SELECT * FROM task WHERE task_id = ?", (task_id,)).fetchone()
        return dict(found) if found is not None else None
    finally:
        conn.close()


def _events(forward_db: Path, task_id: str) -> list[str]:
    conn = sqlite3.connect(forward_db)
    try:
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT event_type FROM task_event WHERE task_id = ? ORDER BY created_at, event_id",
                (task_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _result(
    ews: WebSocketTestSession,
    task_id: str,
    outcome: str,
    *,
    data: dict[str, object] | None = None,
    error: dict[str, object] | None = None,
) -> None:
    frame: dict[str, object] = {
        "type": "result",
        "request_id": new_request_id(),
        "task_id": task_id,
        "outcome": outcome,
    }
    if data is not None:
        frame["data"] = data
    if error is not None:
        frame["error"] = error
    ews.send_json(frame)


def _error_object(code: str, *, retryable: bool) -> dict[str, object]:
    return {
        "code": code,
        "message": f"由 {code} 触发",
        "retryable": retryable,
        "source": "edge-agent",
        "request_id": new_request_id(),
    }


def _ok_data() -> dict[str, object]:
    return {"ok": True, "exit_code": 0, "stdout": "connected", "stderr": "", "duration_ms": 45}


def test_task_018_ttl_exceeded_is_not_dispatched(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """TASK-018：`deadline_ms` 超上限 → `E_TTL_EXCEED`，不下发、不落任务行。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id, deadline_ms=1_800_001)

    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_TTL_EXCEED", reply
    assert reply["error"]["retryable"] is False
    assert _row(forward_db, task_id) is None, "TTL 超限不得落任务行"

    # edge 队列里必须什么都没有：紧跟一跳 ping，下一帧只能是 pong。
    ews.send_json({"type": "ping", "request_id": new_request_id(), "ts": "ts-ttl"})
    assert ews.receive_json()["type"] == "pong", "不得把 task 下发到 edge"


def test_task_017_illegal_action_fails_explicitly(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """TASK-017：未注册的 action 明确失败、不落库为成功（`ljb_exec` 不是合法 action）。"""
    cws, _, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id, action="ljb_exec")
    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_INVALID_PARAMS"
    assert reply["error"]["details"]["field"] == "action", reply["error"]
    assert _row(forward_db, task_id) is None, "非法 action 不得落库为成功"


def test_task_017_bad_params_fails_explicitly(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """TASK-017：`tcp_probe` 缺 `host` → 明确失败，不落库为成功。"""
    cws, _, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id, params={"port": 443})
    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_INVALID_PARAMS"
    assert reply["error"]["details"]["field"] == "params.host", reply["error"]
    assert _row(forward_db, task_id) is None


def test_valid_task_is_dispatched_and_persisted(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """下发成功：`pending → dispatched`，`params` 原样转发；先落库再转发（发送前持久化）。"""
    cws, ews, conn_id = connected_session
    task_id, request_id = _send_task(cws, conn_id=conn_id)

    forwarded = ews.receive_json()
    assert forwarded["type"] == "task", forwarded
    assert forwarded["task_id"] == task_id
    assert forwarded["conn_id"] == conn_id
    assert forwarded["request_id"] == request_id
    assert forwarded["action"] == "tcp_probe"
    assert forwarded["params"] == DEFAULT_PARAMS, "params 原样转发"

    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "dispatched"
    assert row["dispatched_at"] is not None
    assert row["started_at"] is None
    assert row["finished_at"] is None
    assert row["params_md5"] and row["params_redacted_json"]
    assert row["expires_at"]
    assert "dispatched" in _events(forward_db, task_id)


def test_progress_moves_dispatched_to_running_and_is_forwarded(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """`dispatched ──progress──► running`，并刷新 `last_progress_at`、转发给 client。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    ews.send_json(
        {
            "type": "progress",
            "request_id": new_request_id(),
            "task_id": task_id,
            "phase": "running",
            "elapsed_ms": 1200,
        }
    )
    got = cws.receive_json()
    assert got["type"] == "progress" and got["task_id"] == task_id, got

    row = _row(forward_db, task_id)
    assert row is not None and row["status"] == "running"
    assert row["started_at"] is not None and row["last_progress_at"] is not None
    assert "progress" in _events(forward_db, task_id)


def test_result_succeeded_finalizes_task(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """`result(succeeded)` → `succeeded`，`task_output` 落库，结果转发给 client。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(ews, task_id, "succeeded", data=_ok_data())
    got = cws.receive_json()
    assert got["type"] == "result" and got["outcome"] == "succeeded", got

    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "succeeded"
    assert row["outcome"] == "succeeded"
    assert row["exit_code"] == 0
    assert row["duration_ms"] == 45
    assert row["finished_at"] is not None
    assert "result" in _events(forward_db, task_id)

    conn = sqlite3.connect(forward_db)
    try:
        output = conn.execute(
            "SELECT size, md5, head FROM task_output WHERE task_id = ?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    assert output is not None and output[0] > 0 and output[1] and output[2] is not None


def test_task_016a_late_result_does_not_override_cancelled(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """TASK-016a：canceled 后收到迟到结果 → 只记 `task_event`，终态仍 `cancelled`。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(ews, task_id, "cancelled")
    assert cws.receive_json()["outcome"] == "cancelled"
    first = _row(forward_db, task_id)
    assert first is not None and first["status"] == "cancelled"
    finished_at = first["finished_at"]

    _result(ews, task_id, "succeeded", data=_ok_data())
    assert cws.receive_json()["type"] == "result", "迟到结果仍转发，但不改库里的终态"

    after = _row(forward_db, task_id)
    assert after is not None
    assert after["status"] == "cancelled"
    assert after["outcome"] == "cancelled"
    assert after["finished_at"] == finished_at
    assert "late_result" in _events(forward_db, task_id)


def test_terminal_state_is_written_once(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """终态不可再迁移：第二次 result 不覆盖 status/outcome/finished_at。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(ews, task_id, "succeeded", data=_ok_data())
    assert cws.receive_json()["type"] == "result"
    first = _row(forward_db, task_id)
    assert first is not None and first["status"] == "succeeded"

    _result(ews, task_id, "failed", error=_error_object("E_TASK_FAILED", retryable=False))
    assert cws.receive_json()["type"] == "result"
    after = _row(forward_db, task_id)
    assert after is not None
    assert after["status"] == "succeeded"
    assert after["outcome"] == "succeeded"
    assert after["finished_at"] == first["finished_at"]
    assert _events(forward_db, task_id).count("result") == 1
    assert _events(forward_db, task_id).count("late_result") == 1


def test_unknown_outcome_is_timeout_unknown_and_not_retryable(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """P6 自查：`E_TASK_UNKNOWN` 永不被当成可重试；status = `timeout_unknown`。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(
        ews,
        task_id,
        "unknown",
        error=_error_object("E_TASK_UNKNOWN", retryable=False),
    )
    assert cws.receive_json()["type"] == "result"
    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "timeout_unknown"
    assert row["error_code"] == "E_TASK_UNKNOWN"
    assert RETRYABLE[ErrorCode(str(row["error_code"]))] is False


def test_busy_records_failed_with_busy_outcome(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """`11` §4.1：edge 背压 `E_BUSY` → `status=failed, outcome=busy, error_code=E_BUSY`。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(ews, task_id, "busy", error=_error_object("E_BUSY", retryable=True))
    assert cws.receive_json()["type"] == "result"
    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "failed"
    assert row["outcome"] == "busy"
    assert row["error_code"] == "E_BUSY"


def test_cancel_only_marks_request_then_result_cancels(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """§4.1：取消请求只设 `cancel_requested_at`，终态由 edge 结果决定。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    cws.send_json(
        {
            "type": "control",
            "request_id": new_request_id(),
            "task_id": task_id,
            "op": "cancel",
        }
    )
    forwarded = ews.receive_json()
    assert forwarded["type"] == "control" and forwarded["op"] == "cancel", forwarded
    row = _row(forward_db, task_id)
    assert row is not None
    assert row["cancel_requested_at"] is not None
    assert row["status"] == "dispatched", "控制帧本身不得把任务改成终态"

    _result(ews, task_id, "cancelled")
    assert cws.receive_json()["outcome"] == "cancelled"
    assert _row(forward_db, task_id)["status"] == "cancelled"  # type: ignore[index]


def test_no_session_marks_timeout_not_started(
    live_pair: tuple[WebSocketTestSession, WebSocketTestSession],
    forward_db: Path,
) -> None:
    """TASK-001 中心侧分句：下发前失败 → 可重试、不得 unknown，status 记 `timeout_not_started`。"""
    cws, _ = live_pair
    task_id, _ = _send_task(cws, conn_id=new_conn_id())
    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    code = str(reply["error"]["code"])
    assert code in {"E_TASK_NOT_STARTED", "E_SESSION_EXPIRED", "E_DEVICE_OFFLINE"}, reply
    assert reply["error"]["retryable"] is True, reply
    assert code != "E_TASK_UNKNOWN", "下发前断线绝不能判 unknown"

    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "timeout_not_started"
    assert row["error_code"] == code
    assert row["outcome"] == "not_executed"
    assert row["dispatched_at"] is None, "下发前失败不得记 dispatched_at"


def test_device_offline_marks_timeout_not_started(
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
    forward_db: Path,
) -> None:
    """会话还在、对端 edge 已掉线：`E_DEVICE_OFFLINE`，仍可重试、仍不是 unknown。"""
    with center.websocket_connect(CLIENT_PATH) as cws:
        cws.send_json(
            ws_frame(role="client", entity_id=creds["client_id"], secret=creds["client_token"])
        )
        assert cws.receive_json()["type"] == "registered"
        assert cws.receive_json()["type"] == "peers"

        with center.websocket_connect("/ws/v1/edge") as ews:
            ews.send_json(
                ws_frame(role="edge", entity_id=creds["edge_id"], secret=creds["device_secret"])
            )
            assert ews.receive_json()["type"] == "registered"
            assert cws.receive_json()["type"] == "peers_update"

            conn_id = new_conn_id()
            request_id = new_request_id()
            cws.send_json(
                {
                    "type": "connect_request",
                    "request_id": request_id,
                    "conn_id": conn_id,
                    "device_id": creds["edge_id"],
                    "password": creds["device_secret"],
                    "purpose": "P2-02 离线分支",
                }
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

        # `with` 退出会先把 cws 关掉（ExitStack 逆序），所以 edge 掉线产生的
        # `peers_update` 这里读不到；它只影响 `online` 字段，不影响本条判据。
        task_id, _ = _send_task(cws, conn_id=conn_id)
        reply = cws.receive_json()
        assert reply["type"] == "error", reply
        # edge 掉线会把会话标成 `lost`（`registry.SESSION_LOST`），所以这里可能是
        # `E_SESSION_EXPIRED`，也可能是 `E_DEVICE_OFFLINE`——两者都 `retryable=true`，
        # 但都不是 `E_TASK_UNKNOWN`（`05` §五 的断线分界：下发前才算可重试）。
        code = str(reply["error"]["code"])
        assert code in {"E_DEVICE_OFFLINE", "E_SESSION_EXPIRED"}, reply
        assert reply["error"]["retryable"] is True
        assert code != "E_TASK_UNKNOWN"

        row = _row(forward_db, task_id)
        assert row is not None
        assert row["status"] == "timeout_not_started"
        assert row["error_code"] == code
        assert row["device_id"] == creds["edge_id"]
        assert row["dispatched_at"] is None


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"host": "10.0.0.20", "port": 0}, "params.port"),
        ({"host": "10.0.0.20", "port": 65536}, "params.port"),
        ({"host": "10.0.0.20", "port": "443"}, "params.port"),
        ({"host": "10.0.0.20", "port": 443, "timeout_ms": 0}, "params.timeout_ms"),
        ({"host": "10.0.0.20", "port": 443, "timeout_ms": "3s"}, "params.timeout_ms"),
        ({"port": 443, "timeout_ms": 3000}, "params.host"),
        ({"host": "", "port": 443}, "params.host"),
    ],
)
def test_task_017_probe_params_are_validated_before_persisting(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
    params: dict[str, object],
    field: str,
) -> None:
    """`11` §8.4 的参数校验：非法 `port` / `timeout_ms` / 缺 `host` 都在落库前明确失败。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id, params=params)
    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_INVALID_PARAMS"
    assert reply["error"]["details"]["field"] == field, reply["error"]
    assert _row(forward_db, task_id) is None, "非法参数不得落库"

    # edge 队列里必须什么都没有：紧跟一跳 ping，下一帧只能是 pong。
    ews.send_json({"type": "ping", "request_id": new_request_id(), "ts": "ts-params"})
    assert ews.receive_json()["type"] == "pong", "不得把非法任务下发到 edge"


@pytest.mark.parametrize(
    ("action", "params", "field"),
    [
        ("ssh_exec", {"host": "10.0.0.20", "command": "id"}, "params.username"),
        ("ssh_exec", {"host": "10.0.0.20", "username": "admin"}, "params.command"),
        (
            "ssh_exec",
            {"host": "10.0.0.20", "username": "admin", "command": "id", "port": 0},
            "params.port",
        ),
        (
            "ssh_exec",
            {
                "host": "10.0.0.20",
                "username": "admin",
                "command": "id",
                "auth": {"password": "p", "private_key_path": "/k"},
            },
            "params.auth",
        ),
        (
            "ssh_exec",
            {"host": "10.0.0.20", "username": "admin", "command": "id", "auth": "password"},
            "params.auth",
        ),
        (
            "ssh_exec",
            {"host": "10.0.0.20", "username": "admin", "command": "id", "password": ""},
            "params.password",
        ),
        (
            "ssh_exec",
            {
                "host": "10.0.0.20",
                "username": "admin",
                "command": "id",
                "password": "p",
                "auth": {"password": "q"},
            },
            "params.password",
        ),
        ("http_request", {"url": "file:///etc/passwd"}, "params.url"),
        ("http_request", {}, "params.url"),
        (
            "http_request",
            {"url": "http://10.0.0.20/", "headers": ["Accept: */*"]},
            "params.headers",
        ),
        (
            "http_request",
            {"url": "http://10.0.0.20/", "tls_verify": "yes"},
            "params.tls_verify",
        ),
    ],
)
def test_r7_ssh_and_http_params_are_validated_before_persisting(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
    action: str,
    params: dict[str, object],
    field: str,
) -> None:
    """R7 / P7-02：`ssh_exec` 与 `http_request` 的非法参数同样在落库前拒绝。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id, action=action, params=params)
    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_INVALID_PARAMS"
    assert reply["error"]["details"]["field"] == field, reply["error"]
    assert _row(forward_db, task_id) is None, "非法参数不得落库"

    ews.send_json({"type": "ping", "request_id": new_request_id(), "ts": "ts-r7-params"})
    assert ews.receive_json()["type"] == "pong", "不得把非法任务下发到 edge"


def test_task_with_non_positive_deadline_is_rejected(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """`deadline_ms<=0` 不是 TTL 超限而是参数非法；两者都在落库前失败。"""
    cws, _, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id, deadline_ms=0)
    reply = cws.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_INVALID_PARAMS"
    assert reply["error"]["details"]["field"] == "deadline_ms"
    assert _row(forward_db, task_id) is None


@pytest.mark.parametrize(
    ("frame", "field", "from_edge"),
    [
        (
            {"type": "task", "request_id": "req-mal-1", "task_id": "task-1", "bogus": 1},
            "conn_id",
            False,
        ),
        (
            {"type": "progress", "request_id": "req-mal-2", "task_id": "task-1", "elapsed_ms": 1},
            "phase",
            True,
        ),
        (
            {"type": "result", "request_id": "req-mal-3", "task_id": "task-1"},
            "outcome",
            True,
        ),
        (
            {"type": "control", "request_id": "req-mal-4", "task_id": "task-1"},
            "op",
            False,
        ),
    ],
)
def test_malformed_task_frames_report_the_field(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    frame: dict[str, object],
    field: str,
    from_edge: bool,
) -> None:
    """四种任务帧的字段校验失败都回 `E_INVALID_PARAMS(details.field)`，且 `details.type` 保留。

    发帧的一侧必须是协议规定的方向（`task`/`control` 由 client 发、`progress`/`result`
    由 edge 发），否则测到的是「方向不对」那条 fallback 分支，不是字段校验。
    """
    cws, ews, _ = connected_session
    sender = ews if from_edge else cws
    sender.send_json(frame)
    reply = sender.receive_json()
    assert reply["type"] == "error", reply
    assert reply["error"]["code"] == "E_INVALID_PARAMS"
    details = reply["error"]["details"]
    assert details["type"] == frame["type"]
    assert details["field"] == field, details


def test_unknown_task_id_is_not_found(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
) -> None:
    """库中不存在的 `task_id`：progress / result / control 都回 `E_NOT_FOUND`，不凭空建行。

    错误帧回到**发帧的那一端**：edge 发来的 progress/result 报给 edge，client 发来的
    control 报给 client——不跨端串。
    """
    cws, ews, _ = connected_session
    missing = new_task_id()

    ews.send_json(
        {
            "type": "progress",
            "request_id": new_request_id(),
            "task_id": missing,
            "phase": "running",
            "elapsed_ms": 1,
        }
    )
    assert ews.receive_json()["error"]["code"] == "E_NOT_FOUND"

    _result(ews, missing, "succeeded", data=_ok_data())
    assert ews.receive_json()["error"]["code"] == "E_NOT_FOUND"

    cws.send_json(
        {
            "type": "control",
            "request_id": new_request_id(),
            "task_id": missing,
            "op": "cancel",
        }
    )
    assert cws.receive_json()["error"]["code"] == "E_NOT_FOUND"


def test_late_progress_after_terminal_is_recorded_only(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """终态后迟到的 progress：记 `late_progress`，不改 status / last_progress_at。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(ews, task_id, "succeeded", data=_ok_data())
    assert cws.receive_json()["type"] == "result"
    finished = _row(forward_db, task_id)
    assert finished is not None and finished["status"] == "succeeded"

    ews.send_json(
        {
            "type": "progress",
            "request_id": new_request_id(),
            "task_id": task_id,
            "phase": "late",
            "elapsed_ms": 999,
        }
    )
    assert cws.receive_json()["type"] == "progress", "迟到进度仍转发，但不回写终态"

    after = _row(forward_db, task_id)
    assert after is not None
    assert after["status"] == "succeeded"
    assert after["last_progress_at"] == finished["last_progress_at"]
    assert "late_progress" in _events(forward_db, task_id)


def test_cancel_on_terminal_task_is_not_applied(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    forward_db: Path,
) -> None:
    """已终态的任务收到 cancel：不写 `cancel_requested_at`，也不加取消事件。"""
    cws, ews, conn_id = connected_session
    task_id, _ = _send_task(cws, conn_id=conn_id)
    assert ews.receive_json()["type"] == "task"

    _result(ews, task_id, "succeeded", data=_ok_data())
    assert cws.receive_json()["type"] == "result"

    cws.send_json(
        {
            "type": "control",
            "request_id": new_request_id(),
            "task_id": task_id,
            "op": "cancel",
        }
    )
    assert ews.receive_json()["type"] == "control", "控制帧照旧转发给 edge"

    row = _row(forward_db, task_id)
    assert row is not None
    assert row["status"] == "succeeded"
    assert row["cancel_requested_at"] is None
    assert "cancel_requested" not in _events(forward_db, task_id)


def test_task_from_another_client_is_rejected(
    connected_session: tuple[WebSocketTestSession, WebSocketTestSession, str],
    center: TestClient,
    ws_frame: Callable[..., dict[str, object]],
    creds: dict[str, str],
    second_client: str,
) -> None:
    """会话归属不是自己：下发前失败、可重试，不得把别人的会话任务发出去。"""
    _, _, conn_id = connected_session
    with center.websocket_connect(CLIENT_PATH) as other:
        other.send_json(
            ws_frame(role="client", entity_id=second_client, secret=creds["client_token"])
        )
        assert other.receive_json()["type"] == "registered"
        assert other.receive_json()["type"] == "peers"

        task_id, _ = _send_task(other, conn_id=conn_id)
        reply = other.receive_json()
        assert reply["type"] == "error", reply
        assert reply["error"]["code"] == "E_TASK_NOT_STARTED"
        assert reply["error"]["retryable"] is True
        assert reply["error"]["code"] != "E_TASK_UNKNOWN"
        assert task_id  # 监察行由中心端按 task_id 落，不依赖请求端
