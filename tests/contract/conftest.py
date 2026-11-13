"""contract 测试的专用夹具。

`center` / `forward_db` / `creds` / `enroll_batch` 等共享夹具在 `tests/conftest.py`；
这里只放「契约用例专用」的两件：造注册帧、断言注册被拒。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from coglink.common.ids import new_request_id


@pytest.fixture
def set_secret_hash(forward_db: Path) -> Callable[..., None]:
    """TOK-006 的口径：直接把 `secret_hash` 改成不可能匹配的值（`specs` §2 注 2）。"""

    def update(*, role: str, entity_id: str, value: str) -> None:
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            cursor = conn.execute(
                "UPDATE principal SET secret_hash = ? WHERE role = ? AND entity_id = ?",
                (value, role, entity_id),
            )
            assert cursor.rowcount == 1, f"没有命中 {role}/{entity_id} 这条身份"
        finally:
            conn.close()

    return update


@pytest.fixture
def last_seen_at(forward_db: Path) -> Callable[..., str | None]:
    def read(*, role: str, entity_id: str) -> str | None:
        conn = sqlite3.connect(forward_db, isolation_level=None)
        try:
            row = conn.execute(
                "SELECT last_seen_at FROM principal WHERE role = ? AND entity_id = ?",
                (role, entity_id),
            ).fetchone()
            assert row is not None, f"没有命中 {role}/{entity_id} 这条身份"
            return None if row[0] is None else str(row[0])
        finally:
            conn.close()

    return read


@pytest.fixture
def sync_tools(tmp_path: Path) -> object:
    """给只需要「工具面可枚举」的用例一个不联网的 `SyncTools`。

    `build_server` 现在固定挂 17 个工具（P3-12），因此每个契约测试都要给 `sync_*`
    一份实现；这里只装路径，第一次 HTTP 调用才会建客户端。
    """
    from coglink.client.sync_tools import SyncTools

    return SyncTools(
        node_id="node-test",
        workspace=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        api_url="http://center.test",
    )


@pytest.fixture
def register_frame() -> Callable[..., dict[str, object]]:
    """按 `05` §3.2 造 register 帧；`overrides` 用于改坏某一项。"""

    def build(*, role: str, entity_id: str, secret: str, **overrides: object) -> dict[str, object]:
        frame: dict[str, object] = {
            "type": "register",
            "request_id": new_request_id(),
            "role": role,
            "entity_id": entity_id,
            "secret": secret,
            "protocol": 1,
            "capabilities": ["exec"],
            "client_version": "1.0.0",
        }
        frame.update(overrides)
        return frame

    return build


@pytest.fixture
def expect_rejected() -> Callable[[WebSocketTestSession], dict[str, object]]:
    """读一条注册失败回执，并断言连接随即被关闭。

    `10` 的 TOK-001~003 判据写的是「401」。WS 的凭据在首帧 `register` 里，握手阶段
    没有可判的东西，因此拒绝口径是「`registered(ok=false)` + `close(1008)`」——
    与 `05` §3.2 的失败样例一致（详见 `IMPLEMENTATION-NOTES.md` §八.1）。
    """

    def check(ws: WebSocketTestSession) -> dict[str, object]:
        reply = ws.receive_json()
        assert isinstance(reply, dict)
        assert reply["type"] == "registered"
        assert reply["ok"] is False
        error = reply["error"]
        assert isinstance(error, dict)
        assert error["code"] == "E_AUTH_UNAUTHORIZED"
        assert error["retryable"] is False
        assert error["source"] == "center"
        assert error["request_id"] == reply["request_id"]
        assert error["message"]
        assert error["hint"]
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_json()
        assert info.value.code == 1008
        return error

    return check
