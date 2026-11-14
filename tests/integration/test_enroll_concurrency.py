"""TOK-016 / DB-009：并发抢同一设备码。

两条用例性质不同，故分开放：

- DB-009 只碰 SQLite 与单写者队列，断言「唯一约束负责判重，冲突不是脏写」；
- TOK-016 走真 uvicorn + 50 个线程，断言「1 个拿到候选码、其余自动重生后各自成功」。
"""

from __future__ import annotations

import asyncio
import itertools
import json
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
from coglink.center.forward.enroll import EnrollService
from coglink.common.credentials import fingerprint_secret, verify_secret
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

    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key\n", encoding="utf-8")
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
            "security": {"secret_key_file": secret_key.as_posix()},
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


# ------------------------------------------------- R4-01 并发换码撞 uq_principal_install


def test_r4_01_concurrent_rotate_on_same_install_id_never_5xx(
    tmp_path: Path,
    live_center: str,
    creds: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4-01：两个并发 `rotate_identity=true`（同一 `install_id`）不许出现 5xx。

    缺陷形态：一个请求换码成功（201），另一个撞 `uq_principal_install` → 500
    （日志 `UNIQUE constraint failed: principal.install_id`）。根因是「查行」在写事务之外
    （`enroll.py:298`）：两笔请求拿到同一份过期快照，第二笔的 UPDATE 打在已作废的旧行上，
    INSERT 随即撞上第一笔刚插入的新行所持有的 `install_id`。

    **为什么必须 monkeypatch `_find_by_install`**：单写者队列会把两笔写事务排开，朴素的两
    线程并发在坏代码上也是绿的（第二笔预查时已经看到第一笔提交后的新记录，走的是正常
    换码，撞不到冲突）。所以这里在「读完行」之后 `await asyncio.sleep(0.4)`，只对目标
    `install_id` 生效，人为拉开「预查」与「写事务」之间的窗口。

    **关于「两次都拿到可用身份」**：`05` §3.1.1 的换码语义是「新身份接管、旧身份作废」，
    同一 `install_id` 上不可能同时存在两条 `enabled=1` 的记录。因此这里的判据是：
    两笔响应都 < 500 且都带凭据；库里恰好一条 `enabled=1` 持有该 `install_id`；
    该存活记录的 `secret_hash` 能校验通过其中一笔响应的 `device_secret`（即这份身份
    真的可用）；另一笔响应对应的那条记录已被后一笔换码作废（`enabled=0`、`install_id` 已
    让出）——这就是「最后一笔生效」。若实现选择让败者拿 `05` 冻结码表里的可判定错误码，
    下面那条「两笔都带凭据」会失败并把差异暴露出来。
    """
    forward_db = tmp_path / "forward.db"
    execute(
        forward_db,
        "INSERT INTO edge_enroll_token (enroll_id, token_hash, batch_label, enabled,"
        " max_uses, used_count, expires_at, created_at) VALUES (?, ?, ?, 1, NULL, 0, NULL, ?)",
        (new_ulid(), fingerprint_secret(creds["edge_token"]), "r4-01", utc_now_rfc3339()),
    )

    install_id = str(uuid.uuid4())

    # 先正常登记一台，造出「该 install_id 已有现行记录」的局面（后续两笔都走换码分支）。
    seeded = httpx.post(
        f"{live_center}{ENDPOINT}",
        json={
            "edge_token": creds["edge_token"],
            "install_id": install_id,
            "client_version": "1.0.0",
            "rotate_identity": False,
        },
        timeout=60.0,
    )
    assert seeded.status_code == 201, seeded.text

    # 把「预查 → 写事务」的窗口拉开：两笔请求因此拿到同一份过期快照。
    original_find = EnrollService._find_by_install

    async def slow_find(self: EnrollService, target_install_id: str) -> sqlite3.Row | None:
        row = await original_find(self, target_install_id)
        if target_install_id == install_id:
            await asyncio.sleep(0.4)
        return row

    monkeypatch.setattr(EnrollService, "_find_by_install", slow_find)

    start = threading.Barrier(2)

    def rotate_once() -> tuple[int, str]:
        # 屏障让两笔请求尽量同时进入服务层（写事务仍由单写者队列串行化）。
        start.wait(timeout=30)
        response = httpx.post(
            f"{live_center}{ENDPOINT}",
            json={
                "edge_token": creds["edge_token"],
                "install_id": install_id,
                "client_version": "1.0.0",
                "rotate_identity": True,
            },
            timeout=60.0,
        )
        return response.status_code, response.text

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: rotate_once(), range(2)))

    statuses = [status for status, _ in results]
    # ① 两个响应都 < 500：不得因为撞 install_id 唯一约束就变成 5xx。
    assert all(status < 500 for status in statuses), (
        f"并发换码出现了 5xx：{statuses}；响应体：{[text for _, text in results]}"
    )
    assert statuses == [201, 201], f"两笔并发换码都应当成功：{statuses}"

    bodies = [json.loads(text) for _, text in results]
    # 两笔都必须带凭据（不许用空成功糊弄过去）。
    for body in bodies:
        assert body.get("device_secret"), body
        assert body.get("device_code"), body

    # ② 库里该 install_id 只有一条 enabled=1 的 principal。
    holders = query(
        forward_db,
        "SELECT entity_id, device_code, secret_hash, enabled FROM principal WHERE install_id = ?",
        (install_id,),
    )
    live = [row for row in holders if int(row[3]) == 1]
    assert len(live) == 1, f"该 install_id 必须只由一条 enabled=1 的记录持有：{holders}"
    assert len(holders) == 1, f"该 install_id 不该同时挂在多条记录上：{holders}"

    # ③ 存活的那条身份必须真的可用：它的哈希能校验通过某一笔响应的 device_secret。
    live_entity_id, live_device_code, live_secret_hash, _ = live[0]
    matched = [
        body
        for body in bodies
        if str(body.get("device_id")) == str(live_entity_id)
        and str(body.get("device_code")) == str(live_device_code)
        and verify_secret(str(live_secret_hash), str(body.get("device_secret")))
    ]
    assert len(matched) == 1, "存活记录必须对应且只对应一笔响应的凭据（哈希校验通过）"

    # 另一笔响应对应的那条记录已被后一笔换码作废（`05` §3.1.1：新身份接管、旧身份作废）。
    for body in bodies:
        if str(body.get("device_id")) == str(live_entity_id):
            continue
        superseded = query(
            forward_db,
            "SELECT enabled, install_id, superseded_by FROM principal WHERE entity_id = ?",
            (str(body.get("device_id")),),
        )
        assert len(superseded) == 1, superseded
        enabled, still_owns_install, superseded_by = superseded[0]
        assert int(enabled) == 0, "被后一笔换码取代的记录必须已作废"
        assert still_owns_install is None, "作废的记录必须把 install_id 让给新身份"
        assert superseded_by is not None, "作废的记录必须指向它的后继"
