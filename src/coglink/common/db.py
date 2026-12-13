"""SQLite 访问层：PRAGMA 基线、迁移器、单写者队列（P0-04）。

技术基线见 `00` §1.1 与 `04` §八.5：同步 `sqlite3` 驱动 + WAL + 单写者 + `busy_timeout`
+ 在线 `.backup`。本模块只提供前三项与迁移，备份属交付包阶段。

三条硬约束在这里的落法：

1. **只在同一个连接上写。** `SingleWriter` 用一个 `asyncio.Queue` 串行化所有作业，
   消费者是唯一的任务；任何写都必须经过它，禁止业务层自己 `connect()` 后写。
2. **迁移是单事务。** 不用 `executescript()`——它会在执行前隐式提交挂起的事务，
   回滚就失效了（DB-003 会当场变红）。这里按语句切分后逐条 `execute`。
3. **PRAGMA 每条连接都设。** `journal_mode` 落盘，`foreign_keys` / `busy_timeout` 是连接级的，
   漏设等于没有。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeVar, cast

from coglink.common.log import get_logger
from coglink.common.resources import resource_root

__all__ = [
    "ALL_DATABASES",
    "BUSY_TIMEOUT_MS",
    "Database",
    "DbName",
    "SingleWriter",
    "default_migrations_dir",
    "discover_migrations",
    "split_statements",
]

logger = get_logger(__name__)

DbName = Literal[
    "center_admin",
    "center_forward",
    "center_knowledge",
    "client_knowledge",
    "client_tasks",
]

#: `04` §三：中心端三个独立库，不共享连接，也不共享迁移脚本。
#: `client_knowledge` 是本地客户端的 index.db（R3），不属于中心端启动时必须迁移的库。
ALL_DATABASES: tuple[DbName, ...] = ("center_admin", "center_forward", "center_knowledge")

BUSY_TIMEOUT_MS = 5000
SCHEMA_VERSION_KEY = "schema_version"
_SCHEMA_META_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
)
_MIGRATION_NAME = re.compile(r"^(\d{4})_([A-Za-z0-9_]+)\.sql$")
_T = TypeVar("_T")

PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA foreign_keys = ON",
    f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}",
    "PRAGMA synchronous = NORMAL",
    # 避免排序/临时表溢出到不可写的 /var/tmp；test_tok_026 的 200 行批量 UPDATE 需要临时文件。
    "PRAGMA temp_store = MEMORY",
)


# ------------------------------------------------------------------- 迁移器


@dataclass(frozen=True)
class Migration:
    version: int
    path: Path


def default_migrations_dir(name: DbName) -> Path:
    """默认迁移目录（`07` §2.1：`migrations/<db>/`）。

    位置由 `common.resources.resource_root()` 按四级优先级判定：环境变量覆盖、
    PyInstaller 的 `_MEIPASS`、wheel 包内资源、仓库布局。打包形态差异不再渗进
    每个调用点；目录不存在时 `migrate()` 会抛出带路径的错误，而不是静默跳过。
    """
    return resource_root() / "migrations" / name


def discover_migrations(directory: Path) -> list[Migration]:
    """按文件名里的四位版本号排序返回迁移；命名不合规一律拒绝。"""
    if not directory.is_dir():
        raise ValueError(f"迁移目录不存在：{directory}")
    migrations: list[Migration] = []
    for path in sorted(directory.iterdir()):
        if path.suffix != ".sql":
            continue
        matched = _MIGRATION_NAME.match(path.name)
        if matched is None:
            raise ValueError(f"迁移文件名不合规：{path.name}（应为 0001_v1.sql）")
        migrations.append(Migration(version=int(matched.group(1)), path=path))
    if not migrations:
        raise ValueError(f"迁移目录里没有 .sql：{directory}")
    versions = [item.version for item in migrations]
    if len(set(versions)) != len(versions):
        raise ValueError(f"迁移版本号重复：{sorted(versions)}")
    return sorted(migrations, key=lambda item: item.version)


def split_statements(script: str) -> list[str]:
    """把 SQL 脚本切成单条语句。

    不用 `str.split(';')`：注释与字符串字面量里都可能出现分号。
    `sqlite3.complete_statement` 按 SQLite 自己的词法判断，切完仍是原文（含前置注释）。
    """
    statements: list[str] = []
    buffer: list[str] = []
    for line in script.splitlines(keepends=True):
        buffer.append(line)
        candidate = "".join(buffer)
        if sqlite3.complete_statement(candidate):
            statements.append(candidate.strip())
            buffer = []
    tail = "".join(buffer).strip()
    if tail and not _is_comment_only(tail):
        raise ValueError(f"迁移脚本末尾有未闭合的语句：{tail[:80]!r}")
    return statements


def _is_comment_only(fragment: str) -> bool:
    return all(not line.strip() or line.strip().startswith("--") for line in fragment.splitlines())


def _schema_version(conn: sqlite3.Connection) -> int:
    found = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
    ).fetchone()
    if found is None:
        return 0
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = ?", (SCHEMA_VERSION_KEY,)
    ).fetchone()
    if row is None:
        return 0
    return int(row[0])


# --------------------------------------------------------------------- 连接


@dataclass(frozen=True)
class Database:
    """一个库文件 + 它的迁移目录。"""

    path: Path
    migrations_dir: Path

    def connect(self) -> sqlite3.Connection:
        """打开连接并施加 PRAGMA 基线。

        `check_same_thread=False`：单写者会把作业放到默认线程池里执行（避免阻塞事件循环），
        串行化由队列保证，连接不会被两个线程同时使用。
        """
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        for pragma in PRAGMAS:
            conn.execute(pragma)
        return conn

    def schema_version(self) -> int:
        conn = self.connect()
        try:
            return _schema_version(conn)
        finally:
            conn.close()

    def migrate(self) -> int:
        """把库迁到最新版本，返回结果版本号。

        整个迁移（含 `schema_meta` 的创建）在一个 `BEGIN IMMEDIATE` 里完成：
        任何一条语句失败都整体回滚，`schema_version` 不前进（DB-003）。
        重复执行不会重复建表，也不会重复写 `schema_meta`（DB-002）。
        """
        migrations = discover_migrations(self.migrations_dir)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(_SCHEMA_META_DDL)
                conn.execute(
                    "INSERT OR IGNORE INTO schema_meta(key, value) VALUES (?, '0')",
                    (SCHEMA_VERSION_KEY,),
                )
                current = _schema_version(conn)
                applied: list[int] = []
                for migration in migrations:
                    if migration.version <= current:
                        continue
                    script = migration.path.read_text(encoding="utf-8")
                    for statement in split_statements(script):
                        conn.execute(statement)
                    conn.execute(
                        "UPDATE schema_meta SET value = ? WHERE key = ?",
                        (str(migration.version), SCHEMA_VERSION_KEY),
                    )
                    current = migration.version
                    applied.append(migration.version)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()
        if applied:
            logger.info("数据库迁移完成", path=str(self.path), versions=applied)
        return current


# ----------------------------------------------------------------- 单写者


@dataclass
class _Job:
    fn: Callable[[sqlite3.Connection], object] | None
    future: asyncio.Future[object] | None = field(default=None)
    #: `True` 时 `fn` 是协程函数，由消费者在事件循环上 `await`——事务要跨 `await`
    #: 保持打开（审计在提交前写入），期间不再取下一个作业。
    is_async: bool = field(default=False)


_STOP = _Job(fn=None)


class SingleWriter:
    """把所有写操作串到一个消费者上，杜绝并发写导致的 `database is locked`。

    用法：`await writer.start()` … `await writer.execute(...)` … `await writer.close()`。
    读也走同一个队列：`busy_timeout` 只是兜底，R1 的规模不需要为读开第二条连接，
    而走队列能保证「读到自己刚写的行」。
    """

    def __init__(self, database: Database, *, name: str = "") -> None:
        self._database = database
        self._name = name or database.path.name
        self._conn: sqlite3.Connection | None = None
        self._queue: asyncio.Queue[_Job] | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def database_path(self) -> Path:
        return self._database.path

    @property
    def name(self) -> str:
        return self._name

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError(f"单写者 {self._name} 已启动")
        self._conn = self._database.connect()
        self._queue = asyncio.Queue()
        self._task = asyncio.create_task(self._consume(), name=f"coglink-writer-{self._name}")

    async def close(self) -> None:
        if self._task is None or self._queue is None:
            return
        await self._queue.put(_STOP)
        try:
            await self._task
        finally:
            self._task = None
            self._queue = None
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    async def execute(self, sql: str, params: Sequence[object] = ()) -> int:
        def run(conn: sqlite3.Connection) -> object:
            return conn.execute(sql, params).rowcount

        return cast(int, await self._submit(run))

    async def fetch_one(self, sql: str, params: Sequence[object] = ()) -> sqlite3.Row | None:
        def run(conn: sqlite3.Connection) -> object:
            return conn.execute(sql, params).fetchone()

        return cast(sqlite3.Row | None, await self._submit(run))

    async def fetch_all(self, sql: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
        def run(conn: sqlite3.Connection) -> object:
            return conn.execute(sql, params).fetchall()

        return cast(list[sqlite3.Row], await self._submit(run))

    async def transaction(
        self,
        work: Callable[[sqlite3.Connection], _T],
        *,
        before_commit: Callable[[_T], Awaitable[None]] | None = None,
        commit_context: (
            Callable[[sqlite3.Connection], AbstractAsyncContextManager[None]] | None
        ) = None,
    ) -> _T:
        """在单个 `BEGIN IMMEDIATE` 事务里执行 `work`；抛异常即整体回滚。

        `before_commit` 用于把审计写在同一事务的提交之前（`specs/R4-P4.md` 注 10）：
        业务语句已经执行、事务尚未提交，此时若审计抛错，整个业务事务回滚。
        钩子可以 `await` 别的库（审计库与业务库不是同一个文件），期间消费者不会处理
        下一个作业，因此这条连接上的事务边界仍然闭合。`commit_context` 包住审计与
        COMMIT，供文件写入在失败时恢复。
        """
        if before_commit is None and commit_context is None:

            def run(conn: sqlite3.Connection) -> object:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    result = work(conn)
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
                return result

            return cast(_T, await self._submit(run))

        async def run_async(conn: sqlite3.Connection) -> object:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = await asyncio.to_thread(work, conn)
                async with AsyncExitStack() as stack:
                    if commit_context is not None:
                        await stack.enter_async_context(commit_context(conn))
                    if before_commit is not None:
                        await before_commit(result)
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            return result

        return cast(_T, await self._submit_async(run_async))

    async def _submit(self, fn: Callable[[sqlite3.Connection], object]) -> object:
        if self._queue is None or self._conn is None:
            raise RuntimeError(f"单写者 {self._name} 未启动，请先 await start()")
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        await self._queue.put(_Job(fn=fn, future=future))
        return await future

    async def _submit_async(self, fn: Callable[[sqlite3.Connection], Awaitable[object]]) -> object:
        if self._queue is None or self._conn is None:
            raise RuntimeError(f"单写者 {self._name} 未启动，请先 await start()")
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        await self._queue.put(_Job(fn=fn, future=future, is_async=True))
        return await future

    async def _consume(self) -> None:
        conn = self._conn
        queue = self._queue
        if conn is None or queue is None:  # pragma: no cover - start() 保证非空
            raise RuntimeError(f"单写者 {self._name} 的连接未建立")
        while True:
            job = await queue.get()
            try:
                if job.fn is None:
                    return
                try:
                    if job.is_async:
                        # 事务跨 `await` 打开（见 `transaction(before_commit=...)`）：
                        # 消费者在它完成前不取下一个作业，连接不会被别的作业插队使用。
                        async_fn = cast(Callable[[sqlite3.Connection], Awaitable[object]], job.fn)
                        result = await async_fn(conn)
                    else:
                        # sqlite3 是同步驱动；扔到默认线程池里跑，避免长事务卡住事件循环。
                        # 串行化由本队列保证，连接不会同时被两个线程使用。
                        result = await asyncio.to_thread(job.fn, conn)
                except Exception as exc:
                    if job.future is not None and not job.future.done():
                        job.future.set_exception(exc)
                else:
                    if job.future is not None:
                        if job.future.done():
                            logger.debug("作业结果被丢弃：调用方已取消", writer=self._name)
                        else:
                            job.future.set_result(result)
            finally:
                queue.task_done()
