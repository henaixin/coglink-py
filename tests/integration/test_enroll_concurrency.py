"""TOK-016 / DB-009：并发抢同一设备码。

两条用例性质不同，故分开放：

- DB-009 只碰 SQLite 与单写者队列，断言「唯一约束负责判重，冲突不是脏写」；
- TOK-016 走真 uvicorn + 50 个线程，断言「1 个拿到候选码、其余自动重生后各自成功」。
"""

from __future__ import annotations

import asyncio
import itertools
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import uvicorn

from coglink.center.app import create_app
from coglink.common.credentials import fingerprint_secret
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

ENDPOINT = "/api/v1/edge/enroll"


def query(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def execute(forward_db: Path, sql: str, params: tuple[object, ...] = ()) -> int:
    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        return conn.execute(sql, params).rowcount
    finally:
        conn.close()


def center_config(tmp_path: Path):  # type: ignore[no-untyped-def]
    """与 `tests/conftest.py` 同口径的最小 center 配置（integration 目录用不到那些夹具）。"""
    from coglink.common.config import CenterConfig

    return CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "admin.db").as_posix(),
                "forward_db": (tmp_path / "forward.db").as_posix(),
                "knowledge_db": (tmp_path / "knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


async def test_db_009(tmp_path: Path) -> None:
    """DB-009：50 个并发事务抢同一个 `device_code`，只有 1 个成功，其余拿到唯一约束冲突。

    这里刻意直接写 SQL 而不走服务层：本条判的是**库的约束行为**，不是 enroll 的业务分支。
    """
    code = "AAAA-AAAA-AAAA"
    database = Database(
        path=tmp_path / "forward.db", migrations_dir=default_migrations_dir("center_forward")
    )
    database.migrate()
    writer = SingleWriter(database, name="db009")
    await writer.start()
    try:

        def insert(conn: sqlite3.Connection, index: int) -> None:
            conn.execute(
                "INSERT INTO principal"
                " (principal_id, role, entity_id, device_code, install_id, secret_hash, created_at)"
                " VALUES (?, 'edge', ?, ?, ?, 'x', ?)",
                (new_ulid(), f"dev-{index:032x}", code, f"install-{index}", utc_now_rfc3339()),
            )

        async def attempt(index: int) -> str:
            try:
                await writer.transaction(lambda conn: insert(conn, index))
            except sqlite3.IntegrityError:
                return "conflict"
            return "ok"

        results = await asyncio.gather(*(attempt(index) for index in range(50)))

        assert results.count("ok") == 1, f"只能有 1 个成功，实际 {results.count('ok')}"
        assert results.count("conflict") == 49, "其余必须是唯一约束冲突，而不是静默脏写"
        rows = await writer.fetch_all(
            "SELECT entity_id FROM principal WHERE device_code = ?", (code,)
        )
        assert len(rows) == 1
    finally:
        await writer.close()


@pytest.fixture
def live_center(tmp_path: Path) -> Iterator[str]:
    """真 uvicorn（真线程、真端口）：`TestClient` 是同步的，造不出真并发。"""
    app = create_app(center_config(tmp_path))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, name="uvicorn-test", daemon=True)
    thread.start()

    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn 未能在 15s 内启动")
        time.sleep(0.02)

    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def test_tok_016(
    tmp_path: Path,
    live_center: str,
    creds: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    fast_secret_hash: None,
) -> None:
    """TOK-016：50 个 enroll 抢同一候选码 → 1 个成功、其余重生后各自成功，无两台同码。"""
    import coglink.center.forward.enroll as enroll_module

    forward_db = tmp_path / "forward.db"
    execute(
        forward_db,
        "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
        " max_uses, used_count, expires_at, created_at) VALUES (?, ?, ?, 1, NULL, 0, NULL, ?)",
        (new_ulid(), fingerprint_secret(creds["edge_token"]), "concurrent", utc_now_rfc3339()),
    )

    fixed = "ZZZZ-ZZZZ-ZZZZ"
    counter = itertools.count()
    lock = threading.Lock()
    real_factory = enroll_module.new_device_code

    def stub() -> str:
        with lock:
            index = next(counter)
        # 前 50 次都返回同一个码：模拟「50 个请求同时抢一个候选码」。
        return fixed if index < 50 else real_factory()

    monkeypatch.setattr(enroll_module, "new_device_code", stub)

    def enroll_once(index: int) -> tuple[int, dict[str, object]]:
        response = httpx.post(
            f"{live_center}{ENDPOINT}",
            json={
                "edge_token": creds["edge_token"],
                "install_id": str(uuid.uuid4()),
                "client_version": "1.0.0",
                "rotate_identity": False,
            },
            timeout=60.0,
        )
        body: dict[str, object] = response.json()
        return response.status_code, body

    with ThreadPoolExecutor(max_workers=50) as pool:
        results = list(pool.map(enroll_once, range(50)))

    statuses = [status for status, _ in results]
    assert statuses.count(201) == 50, f"其余必须自动重生后成功，实际状态码：{sorted(statuses)}"

    codes = [str(body["device_code"]) for _, body in results]
    assert len(set(codes)) == 50, "同一候选码只能有一台拿到"
    assert codes.count(fixed) == 1

    duplicates = query(
        forward_db,
        "SELECT device_code, COUNT(*) AS n FROM principal WHERE device_code IS NOT NULL"
        " GROUP BY device_code HAVING n > 1",
    )
    assert duplicates == [], f"库里出现同码记录：{duplicates}"
    rows = query(forward_db, "SELECT COUNT(*) FROM principal WHERE role = 'edge'")
    assert int(rows[0][0]) == 50
