"""DB-001 / DB-002 / DB-003 / DB-005 / DB-006：三库 schema v1 与 DB 访问层。

判据来自 `specs/R1-P0P1.md` §2：
- DB-001 三库均建为 schema v1（含 `edge_enroll_token` / `edge_enroll_event`）；
- DB-002 重复执行迁移幂等，无重复表/重复行；
- DB-003 迁移中途失败 → 事务回滚，`schema_version` 不前进；
- DB-005 单写者队列生效，无未处理 `database is locked`；
- DB-006 全库只有 `principal.secret_hash` 一处，`kb_node` 无 `token_hash` 列。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from coglink.common.db import (
    ALL_DATABASES,
    BUSY_TIMEOUT_MS,
    Database,
    SingleWriter,
    default_migrations_dir,
    discover_migrations,
    split_statements,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO_ROOT / "migrations"

EXPECTED_TABLES: dict[str, set[str]] = {
    "center_admin": {
        "schema_meta",
        "admin_user",
        "admin_session",
        "admin_token",
        "admin_audit",
        "admin_idempotency",
        "admin_login_lock",
    },
    "center_forward": {
        "schema_meta",
        "principal",
        "edge_enroll_token",
        "edge_enroll_event",
        "task",
        "task_event",
        "task_output",
    },
    "center_knowledge": {
        "schema_meta",
        "kb_blob",
        "kb_release",
        "kb_release_file",
        "kb_draft",
        "kb_draft_file",
        "kb_submission",
        "kb_submission_file",
        "kb_node",
        "kb_node_applied",
        "kb_sync_event",
    },
}

EXPECTED_SCHEMA_VERSION: dict[str, int] = {
    "center_admin": 2,
    "center_forward": 3,
    "center_knowledge": 1,
}

EXPECTED_INDEXES: dict[str, set[str]] = {
    "center_admin": {
        "idx_admin_session_expiry",
        "idx_admin_audit_time",
        "idx_admin_audit_request",
        "idx_admin_token_prefix",
        "idx_admin_login_lock_locked_until",
    },
    "center_forward": {
        "uq_principal_device_code",
        "uq_principal_install",
        "idx_principal_edge_seen",
        "idx_principal_edge_purged",
        "idx_enroll_event_device",
        "idx_enroll_event_time",
        "idx_task_status_expires",
        "idx_task_device_time",
        "idx_task_request",
        "idx_task_created_at",
        "idx_task_event_task",
    },
    "center_knowledge": {
        "idx_release_file_path",
        "idx_submission_status_time",
        "idx_sync_event_node_time",
    },
}


def _db(tmp_path: Path, name: str) -> Database:
    return Database(path=tmp_path / f"{name}.db", migrations_dir=MIGRATIONS / name)


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows if not str(row[0]).startswith("sqlite_")}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    return {row[0] for row in rows if not str(row[0]).startswith("sqlite_")}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


# ---------------------------------------------------------------- DB-001


@pytest.mark.parametrize("name", ALL_DATABASES)
def test_db_001(tmp_path: Path, name: str) -> None:
    """空目录启动：三库均建为 schema v1，表集合与 `11` §3.1/3.2/3.3 全量一致。"""
    database = _db(tmp_path, name)
    assert database.migrate() == EXPECTED_SCHEMA_VERSION[name]

    conn = database.connect()
    try:
        assert _tables(conn) == EXPECTED_TABLES[name]
        assert EXPECTED_INDEXES[name] <= _indexes(conn)
        stored = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'")
        assert stored.fetchone()[0] == str(EXPECTED_SCHEMA_VERSION[name])
        # 通用 PRAGMA：WAL 落盘，其余按连接生效。
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_MS
    finally:
        conn.close()


def test_db_001_enroll_tables_are_forward_only(tmp_path: Path) -> None:
    """`10` DB-001 点名 enroll 两张表必须在 forward.db（不能在 admin/knowledge）。"""
    forward = _db(tmp_path, "center_forward").migrate()
    assert forward == EXPECTED_SCHEMA_VERSION["center_forward"]
    conn = _db(tmp_path, "center_forward").connect()
    try:
        cols = _columns(conn, "edge_enroll_event")
        assert {"enroll_id", "device_id", "install_id", "result"} <= cols
        assert "token_hash" in _columns(conn, "edge_enroll_token")
    finally:
        conn.close()

    for other in ("center_admin", "center_knowledge"):
        connection = _db(tmp_path, other).connect()
        try:
            assert "edge_enroll_token" not in _tables(connection)
            assert "edge_enroll_event" not in _tables(connection)
        finally:
            connection.close()


def test_db_001_foreign_keys_are_enforced(tmp_path: Path) -> None:
    """`foreign_keys = ON` 必须是真生效，而不只是 PRAGMA 回了 1。"""
    database = _db(tmp_path, "center_forward")
    database.migrate()
    conn = database.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO task_event (event_id, task_id, event_type, created_at)"
                " VALUES ('evt-1', 'task-missing', 'progress', '2026-11-11T00:00:00.000Z')"
            )
    finally:
        conn.close()


# ---------------------------------------------------------------- DB-002


@pytest.mark.parametrize("name", ALL_DATABASES)
def test_db_002(tmp_path: Path, name: str) -> None:
    """重复执行迁移：幂等，无重复表、`schema_meta` 只有一行。"""
    database = _db(tmp_path, name)
    expected = EXPECTED_SCHEMA_VERSION[name]
    assert database.migrate() == expected
    assert database.migrate() == expected
    assert database.migrate() == expected

    conn = database.connect()
    try:
        assert _tables(conn) == EXPECTED_TABLES[name]
        rows = conn.execute("SELECT COUNT(*) FROM schema_meta").fetchone()[0]
        assert rows == 1
        duplicated = conn.execute(
            "SELECT name, COUNT(*) AS c FROM sqlite_master GROUP BY name HAVING c > 1"
        ).fetchall()
        assert duplicated == []
    finally:
        conn.close()


def test_db_002_other_connection_sees_same_file(tmp_path: Path) -> None:
    """迁移结果落在文件里，不是某个连接的状态。"""
    database = _db(tmp_path, "center_knowledge")
    database.migrate()
    reopened = Database(path=database.path, migrations_dir=MIGRATIONS / "center_knowledge")
    assert reopened.schema_version() == 1


# ---------------------------------------------------------------- DB-003


def test_db_003_failure_rolls_back_everything(tmp_path: Path) -> None:
    """首次迁移中途失败：整体回滚，连 `schema_meta` 都不留。"""
    migrations = tmp_path / "center_admin"
    migrations.mkdir()
    (migrations / "0001_v1.sql").write_text(
        "CREATE TABLE good (id TEXT PRIMARY KEY);\nCREATE TABLE good (id TEXT PRIMARY KEY);\n",
        encoding="utf-8",
    )
    database = Database(path=tmp_path / "admin.db", migrations_dir=migrations)

    with pytest.raises(sqlite3.OperationalError):
        database.migrate()

    conn = sqlite3.connect(database.path)
    try:
        assert _tables(conn) == set()
    finally:
        conn.close()


def test_db_003_version_does_not_advance(tmp_path: Path) -> None:
    """已到 v1 的库再跑一个坏迁移：版本停在 1，坏迁移建的表不残留。"""
    migrations = tmp_path / "center_admin"
    migrations.mkdir()
    (migrations / "0001_v1.sql").write_text(
        "CREATE TABLE good (id TEXT PRIMARY KEY);\n", encoding="utf-8"
    )
    database = Database(path=tmp_path / "admin.db", migrations_dir=migrations)
    assert database.migrate() == 1

    (migrations / "0002_bad.sql").write_text(
        "CREATE TABLE extra (id TEXT);\nCREATE TABLE extra (id TEXT);\n", encoding="utf-8"
    )

    with pytest.raises(sqlite3.OperationalError):
        database.migrate()

    assert database.schema_version() == 1
    conn = database.connect()
    try:
        assert _tables(conn) == {"schema_meta", "good"}
    finally:
        conn.close()


# ---------------------------------------------------------------- DB-005


async def test_db_005_concurrent_writes_are_serialized(tmp_path: Path) -> None:
    """50 个并发事务 + 50 个并发插入全部成功，计数精确，无 `database is locked`。"""
    database = _db(tmp_path, "center_forward")
    database.migrate()
    writer = SingleWriter(database)
    await writer.start()
    try:
        await writer.execute("CREATE TABLE counter (id INTEGER PRIMARY KEY, n INTEGER NOT NULL)")
        await writer.execute("INSERT INTO counter (id, n) VALUES (1, 0)")

        async def bump() -> None:
            def work(conn: sqlite3.Connection) -> None:
                conn.execute("UPDATE counter SET n = n + 1 WHERE id = 1")

            await writer.transaction(work)

        await asyncio.gather(*(bump() for _ in range(50)))

        for index in range(100, 150):
            await writer.execute("INSERT INTO counter (id, n) VALUES (?, 0)", (index,))

        bump_row = await writer.fetch_one("SELECT n FROM counter WHERE id = 1")
        assert bump_row is not None
        assert bump_row["n"] == 50

        count_row = await writer.fetch_one("SELECT COUNT(*) AS c FROM counter")
        assert count_row is not None
        assert count_row["c"] == 51
    finally:
        await writer.close()


def test_db_005_busy_timeout_waits_instead_of_failing(tmp_path: Path) -> None:
    """另一条连接持写事务时，新写入按 `busy_timeout` 等待，而不是立刻报 locked。"""
    database = _db(tmp_path, "center_admin")
    database.migrate()

    holder = database.connect()
    holder.execute("CREATE TABLE t (n INTEGER NOT NULL)")
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO t VALUES (1)")

    def release_after_delay() -> None:
        time.sleep(0.2)
        holder.execute("COMMIT")

    thread = threading.Thread(target=release_after_delay)
    thread.start()

    other = database.connect()
    started = time.monotonic()
    try:
        other.execute("INSERT INTO t VALUES (2)")
        waited = time.monotonic() - started
    finally:
        thread.join()
        other.close()

    rows = holder.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    holder.close()
    assert rows == 2
    assert waited >= 0.15


# ---------------------------------------------------------------- DB-006


def test_db_006_only_one_secret_hash(tmp_path: Path) -> None:
    """全库只有 `principal.secret_hash`；`kb_node` 无 `token_hash`；无 `client_token_hash`。"""
    found: list[tuple[str, str, str]] = []
    for name in ALL_DATABASES:
        database = _db(tmp_path, name)
        database.migrate()
        conn = database.connect()
        try:
            for table in _tables(conn):
                for column in _columns(conn, table):
                    if column in {"secret_hash", "token_hash", "client_token_hash"}:
                        found.append((name, table, column))
        finally:
            conn.close()

    assert [item for item in found if item[2] == "secret_hash"] == [
        ("center_forward", "principal", "secret_hash")
    ]
    assert [item for item in found if item[2] == "client_token_hash"] == []
    assert {item[1] for item in found if item[2] == "token_hash"} == {
        "admin_token",
        "edge_enroll_token",
    }


# ------------------------------------------------------- 迁移器自身的边界


def test_discover_migrations_rejects_bad_filename(tmp_path: Path) -> None:
    (tmp_path / "v1.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValueError, match="文件名"):
        discover_migrations(tmp_path)


def test_discover_migrations_rejects_duplicate_version(tmp_path: Path) -> None:
    (tmp_path / "0001_v1.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "0001_again.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        discover_migrations(tmp_path)


def test_discover_migrations_rejects_empty_dir(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="没有"):
        discover_migrations(tmp_path)


def test_split_statements_handles_comments_and_strings(tmp_path: Path) -> None:
    script = (
        "-- 表注释里可以有分号；但不是语句结束\n"
        "CREATE TABLE a (v TEXT DEFAULT 'x;y');\n"
        "\n"
        "CREATE TABLE b (v TEXT); -- 行尾注释\n"
    )
    statements = split_statements(script)
    assert len(statements) == 2
    assert statements[0].startswith("--")
    assert "CREATE TABLE b" in statements[1]


def test_split_statements_rejects_unclosed() -> None:
    with pytest.raises(ValueError, match="未闭合"):
        split_statements("CREATE TABLE a (id TEXT\n")


def test_default_migrations_dir_points_at_repo_layout() -> None:
    """`07` §2.1：迁移脚本在仓库根的 `migrations/<db>/`。"""
    for name in ALL_DATABASES:
        assert default_migrations_dir(name) == MIGRATIONS / name
        assert default_migrations_dir(name).is_dir()


async def test_writer_requires_start(tmp_path: Path) -> None:
    writer = SingleWriter(_db(tmp_path, "center_admin"))
    with pytest.raises(RuntimeError, match="未启动"):
        await writer.execute("SELECT 1")


async def test_writer_start_twice_is_rejected(tmp_path: Path) -> None:
    database = _db(tmp_path, "center_admin")
    database.migrate()
    writer = SingleWriter(database)
    await writer.start()
    try:
        with pytest.raises(RuntimeError, match="已启动"):
            await writer.start()
    finally:
        await writer.close()


async def test_transaction_rolls_back_on_exception(tmp_path: Path) -> None:
    """事务里抛异常 → 整体回滚，不留半条记录，也不吞异常。"""
    database = _db(tmp_path, "center_admin")
    database.migrate()
    writer = SingleWriter(database)
    await writer.start()
    try:
        await writer.execute("CREATE TABLE t (n INTEGER NOT NULL)")
        await writer.execute("INSERT INTO t VALUES (1)")

        def fail(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO t VALUES (2)")
            raise ZeroDivisionError("boom")

        with pytest.raises(ZeroDivisionError):
            await writer.transaction(fail)

        row = await writer.fetch_one("SELECT COUNT(*) AS c FROM t")
        assert row is not None
        assert row["c"] == 1
    finally:
        await writer.close()


def test_schema_version_of_fresh_file_is_zero(tmp_path: Path) -> None:
    database = _db(tmp_path, "center_admin")
    assert database.schema_version() == 0
    assert database.migrate() == EXPECTED_SCHEMA_VERSION["center_admin"]
    assert database.schema_version() == EXPECTED_SCHEMA_VERSION["center_admin"]


def test_schema_version_without_row_is_zero(tmp_path: Path) -> None:
    """表在、行不在，也算未迁移（不能当成 v1）。"""
    database = _db(tmp_path, "center_admin")
    conn = database.connect()
    try:
        conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    finally:
        conn.close()
    assert database.schema_version() == 0


def test_missing_migrations_dir_fails_before_creating_database(tmp_path: Path) -> None:
    database = Database(path=tmp_path / "x.db", migrations_dir=tmp_path / "nope")
    with pytest.raises(ValueError, match="迁移目录不存在"):
        database.migrate()
    assert not database.path.exists()


async def test_writer_reads_own_writes_and_close_is_idempotent(tmp_path: Path) -> None:
    database = _db(tmp_path, "center_admin")
    database.migrate()
    writer = SingleWriter(database, name="admin-writer")
    assert writer.name == "admin-writer"
    await writer.close()  # 未启动时关闭是安全的

    await writer.start()
    try:
        await writer.execute("CREATE TABLE t (n INTEGER NOT NULL)")
        await writer.execute("INSERT INTO t VALUES (1)")
        await writer.execute("INSERT INTO t VALUES (2)")
        rows = await writer.fetch_all("SELECT n FROM t ORDER BY n")
        assert [row["n"] for row in rows] == [1, 2]
    finally:
        await writer.close()
    await writer.close()


# ------------------------------------------- 启动级判据：三库都要被真的建出来


def test_db_001_center_start_builds_all_three_databases(tmp_path: Path) -> None:
    """`04` §8.6：空库首次启动就建三库为 schema v1（R1-08）。

    `test_db_001` 是逐库调 `Database.migrate()`，它绿只说明「迁移器能建三库」，
    不说明产品启动会建第三个——`CenterRuntime.start` 少接一个库，那些用例照样全绿。
    这里走真实 lifespan，断言三个文件都在、版本都是 1。
    """
    from starlette.testclient import TestClient

    from coglink.center.app import create_app
    from coglink.common.config import CenterConfig

    secret_key = tmp_path / "etc" / "secret_key"
    secret_key.parent.mkdir(parents=True, exist_ok=True)
    secret_key.write_text("test-secret-key\n", encoding="utf-8")
    config = CenterConfig.model_validate(
        {
            "version": 1,
            "server": {"public_url": "https://coglink.test"},
            "storage": {
                "admin_db": (tmp_path / "center_admin.db").as_posix(),
                "forward_db": (tmp_path / "center_forward.db").as_posix(),
                "knowledge_db": (tmp_path / "center_knowledge.db").as_posix(),
                "blob_dir": (tmp_path / "blobs").as_posix(),
            },
            "security": {"secret_key_file": secret_key.as_posix()},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )

    with TestClient(create_app(config)):
        pass

    for name in ALL_DATABASES:
        path = tmp_path / f"{name}.db"
        assert path.is_file(), f"启动后缺少 {name}.db：`CenterRuntime.start` 没接这个库"
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            assert _tables(conn) == EXPECTED_TABLES[name]
            stored = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            assert stored[0] == str(EXPECTED_SCHEMA_VERSION[name])
        finally:
            conn.close()


def test_db_001_admin_token_prefix_and_expiry_columns(tmp_path: Path) -> None:
    """P4-01 注 5：`admin_token` 新增 `prefix` 与 `expires_at` 两列，旧迁移不被改写。"""
    database = _db(tmp_path, "center_admin")
    assert database.migrate() == EXPECTED_SCHEMA_VERSION["center_admin"]
    conn = database.connect()
    try:
        columns = _columns(conn, "admin_token")
        assert {"prefix", "expires_at"} <= columns
        assert _columns(conn, "admin_login_lock") >= {
            "username",
            "failure_count",
            "window_started_at",
            "locked_until",
            "last_failed_at",
        }
    finally:
        conn.close()
