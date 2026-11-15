"""R6 / P6-01：五条性能判据（`specs/R6-P6.md` §2 注 4a）。

全部是**开发机基线**：测的是本机真实 SQLite、真实 FTS5、真实进程 CPU/RSS，数值打印在
用例输出里，供对账表抄录。没有把被测路径换成 mock；PERF-002 用真实 `TaskManager`，
PERF-003/004 用真实 `KnowledgeIndex`，PERF-006 用真实 `TaskAudit` + 100 万行 SQLite。
"""

from __future__ import annotations

import asyncio
import json
import os
import resource
import socket
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from coglink.center.admin.tasks import TaskAudit
from coglink.center.forward.registry import ConnectionRegistry
from coglink.center.forward.tasks import TaskManager
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.kb.index import IndexDocument, KnowledgeIndex
from coglink.protocol.ws import ResultMessage, TaskMessage, TaskOutcome

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ENV: dict[str, str] = {**os.environ, "PYTHONPATH": str(ROOT / "src")}


def _rss_mb() -> float:
    """当前进程 RSS（Linux 的 `ru_maxrss` 单位是 KiB）。"""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _current_rss_mb() -> float:
    """当前 RSS（不是峰值）：用于算一次操作带来的增量。"""
    with open("/proc/self/status", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    return _rss_mb()


# ---------------------------------------------------------------- PERF-002


class _CpuSampler:
    """按固定间隔读进程累计 CPU 时间，峰值 = 单个采样窗口内的 CPU / wall。"""

    def __init__(self, interval_s: float = 0.005) -> None:
        self.interval_s = interval_s
        self.samples: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="perf-002-cpu", daemon=True)

    def __enter__(self) -> _CpuSampler:
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        last_cpu = time.process_time()
        last_wall = time.perf_counter()
        while not self._stop.wait(self.interval_s):
            cpu = time.process_time()
            wall = time.perf_counter()
            self.samples.append((cpu - last_cpu) / max(wall - last_wall, 1e-9))
            last_cpu, last_wall = cpu, wall


def _task(index: int) -> TaskMessage:
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action="tcp_probe",
        params={"host": f"10.0.0.{index % 200 + 1}", "port": 443, "timeout_ms": 2000},
        heartbeat_interval_ms=30_000,
        deadline_ms=1_800_000,
        stale_ttl_ms=65_000,
    )


def _result(task: TaskMessage) -> ResultMessage:
    return ResultMessage(
        request_id=new_request_id(),
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data={"ok": True, "exit_code": 0, "stdout": "connected", "stderr": "", "duration_ms": 3},
    )


async def test_perf_002(forward_db: Path) -> None:
    """PERF-002：20 个并发任务无状态丢失；进程 CPU 峰值 < 单核 80%。"""
    database = Database(path=forward_db, migrations_dir=default_migrations_dir("center_forward"))
    writer = SingleWriter(database, name="perf-002")
    manager = TaskManager(writer, ConnectionRegistry())
    await writer.start()
    tasks = [_task(index) for index in range(20)]
    started = time.perf_counter()
    try:
        with _CpuSampler() as sampler:
            await asyncio.gather(
                *(
                    manager.create_dispatched(
                        task, client_id="perf-client", device_id="perf-device"
                    )
                    for task in tasks
                )
            )
            await asyncio.gather(*(manager.finalize_result(_result(task)) for task in tasks))
        elapsed = time.perf_counter() - started
    finally:
        await writer.close()

    conn = sqlite3.connect(forward_db, isolation_level=None)
    try:
        statuses = [
            str(row[0])
            for row in conn.execute("SELECT status FROM task ORDER BY created_at, task_id")
        ]
        result_events = int(
            conn.execute("SELECT COUNT(*) FROM task_event WHERE event_type = 'result'").fetchone()[
                0
            ]
        )
    finally:
        conn.close()

    peak = max(sampler.samples, default=0.0)
    average = sum(sampler.samples) / len(sampler.samples) if sampler.samples else 0.0
    print(
        f"[PERF-002] elapsed={elapsed * 1000:.1f}ms tasks={len(statuses)} "
        f"result_events={result_events} cpu_peak={peak * 100:.1f}% "
        f"cpu_avg={average * 100:.1f}% samples={len(sampler.samples)}"
    )

    assert len(statuses) == 20, statuses
    assert statuses.count("succeeded") == 20, statuses
    assert result_events == 20
    assert peak < 0.80, f"CPU 峰值 {peak * 100:.1f}% 超过单核 80%"


# ---------------------------------------------------------------- PERF-003 / 004


@dataclass(frozen=True)
class _Indexed:
    index: KnowledgeIndex
    documents: int
    rebuild_ms: float
    rss_delta_mb: float
    peak_rss_mb: float


@pytest.fixture(scope="module")
def indexed_10k(tmp_path_factory: pytest.TempPathFactory) -> _Indexed:
    """10,000 篇 Markdown 建一次索引，PERF-003 记录指标、PERF-004 复用同一份库。"""
    root = tmp_path_factory.mktemp("perf-index")
    database = Database(
        path=root / "index.db", migrations_dir=default_migrations_dir("client_knowledge")
    )
    index = KnowledgeIndex(database)
    index.migrate()
    documents = [
        IndexDocument(
            origin="local",
            path=f"notes/doc-{number:05d}.md",
            content=(
                f"---\ntitle: 网络板卡 {number}\ntags: [硬件, 网络]\n---\n"
                f"这是第 {number} 篇文档，记录交换机、板卡与链路状态。\n"
            ).encode()
            * 8,
            mtime="2026-11-15T00:00:00.000Z",
        )
        for number in range(10_000)
    ]
    before = _current_rss_mb()
    started = time.perf_counter()
    rebuilt = index.rebuild(documents)
    rebuild_ms = (time.perf_counter() - started) * 1000
    after = _current_rss_mb()
    peak = _rss_mb()
    assert rebuilt.documents == 10_000
    return _Indexed(
        index=index,
        documents=rebuilt.documents,
        rebuild_ms=rebuild_ms,
        rss_delta_mb=max(0.0, after - before),
        peak_rss_mb=peak,
    )


def test_perf_003(indexed_10k: _Indexed) -> None:
    """PERF-003：10,000 篇 Markdown 建索引，记录耗时与内存。"""
    status = indexed_10k.index.status()
    print(
        f"[PERF-003] documents={indexed_10k.documents} rebuild={indexed_10k.rebuild_ms:.1f}ms "
        f"rss_delta={indexed_10k.rss_delta_mb:.1f}MB peak_rss={indexed_10k.peak_rss_mb:.1f}MB"
    )
    assert indexed_10k.documents == 10_000
    assert status.documents == 10_000
    assert indexed_10k.rebuild_ms < 120_000, "10k 建索引超过 120 秒，视为明显回归"


def test_perf_004(indexed_10k: _Indexed) -> None:
    """PERF-004：1,000 次 FTS5 查询，P95 < 200 ms（开发机基线）。"""
    terms = [f"板卡 {number}" for number in range(1_000)]
    timings: list[float] = []
    for query in terms:
        started = time.perf_counter()
        result = indexed_10k.index.search(query)
        timings.append((time.perf_counter() - started) * 1000)
        assert result.total >= 0

    timings.sort()
    p50 = timings[len(timings) // 2]
    p95 = timings[max(0, int(len(timings) * 0.95) - 1)]
    print(f"[PERF-004] queries=1000 p50={p50:.2f}ms p95={p95:.2f}ms max={timings[-1]:.2f}ms")
    assert p95 < 200.0, f"P95 {p95:.2f}ms 超过 200ms"


# ---------------------------------------------------------------- PERF-005


def _build_100mb_bundle(path: Path, *, files: int = 20, chunk_mb: int = 5) -> int:
    """写一个 100 MB 的 zip（20 × 5 MB 随机正文），返回字节数。"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for number in range(files):
            archive.writestr(
                f"files/blob-{number:02d}.bin",
                os.urandom(chunk_mb * 1024 * 1024),
            )
    return path.stat().st_size


def _free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = int(probe.getsockname()[1])
    probe.close()
    return port


def test_perf_005(tmp_path: Path) -> None:
    """PERF-005：100 MB 增量包流式下载，峰值 RSS 有界（不一次性读入）。

    服务端与客户端各起一个独立进程：服务端按 64 KiB 分块发文件，客户端用
    `httpx.stream` 分块消费。只有这样，测到的峰值 RSS 才是**下载侧**的，而不是
    把服务端构造的 100 MB 正文算进同一个进程。
    """
    bundle = tmp_path / "bundle.zip"
    size = _build_100mb_bundle(bundle)
    assert size >= 100 * 1024 * 1024, f"包只有 {size / 1024 / 1024:.1f}MB"
    port = _free_port()

    server_script = tmp_path / "bundle_server.py"
    server_script.write_text(
        textwrap.dedent(
            """
            import http.server, shutil, sys

            path, port = sys.argv[1], int(sys.argv[2])

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    if self.path.split("?")[0] != "/api/v1/kb/releases/V1.0/bundle":
                        self.send_error(404)
                        return
                    size = __import__("os").path.getsize(path)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(size))
                    self.send_header("X-Bundle-Version", "V1.0")
                    self.end_headers()
                    with open(path, "rb") as handle:
                        shutil.copyfileobj(handle, self.wfile, 64 * 1024)

                def log_message(self, *args: object) -> None:
                    return

            http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
            """
        ),
        encoding="utf-8",
    )
    server = subprocess.Popen(
        [sys.executable, str(server_script), str(bundle), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError("本地 100MB 下载服务未启动")

        client_script = tmp_path / "stream_client.py"
        client_script.write_text(
            textwrap.dedent(
                """
                import hashlib, json, resource, sys
                import httpx

                url = sys.argv[1]
                baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
                digest = hashlib.md5()
                received = 0
                with httpx.stream("GET", url, timeout=120) as response:
                    response.raise_for_status()
                    for chunk in response.iter_bytes(64 * 1024):
                        digest.update(chunk)
                        received += len(chunk)
                peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
                print(json.dumps({
                    "bytes": received,
                    "md5": digest.hexdigest(),
                    "baseline_mb": baseline,
                    "peak_mb": peak,
                }))
                """
            ),
            encoding="utf-8",
        )
        completed = subprocess.run(
            [
                sys.executable,
                str(client_script),
                f"http://127.0.0.1:{port}/api/v1/kb/releases/V1.0/bundle",
            ],
            cwd=ROOT,
            env=SOURCE_ENV,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    finally:
        server.terminate()
        try:
            server.wait(timeout=8)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)

    delta = float(payload["peak_mb"]) - float(payload["baseline_mb"])
    print(
        f"[PERF-005] bundle={size / 1024 / 1024:.1f}MB bytes={payload['bytes']} "
        f"baseline={payload['baseline_mb']:.1f}MB peak={payload['peak_mb']:.1f}MB "
        f"delta={delta:.1f}MB"
    )
    assert payload["bytes"] == size
    assert delta < 64.0, f"100MB 流式下载让 RSS 增长 {delta:.1f}MB，说明被一次性读入"


# ---------------------------------------------------------------- PERF-006


@pytest.fixture(scope="module")
def million_task_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """造 1,000,000 行 task；建库时间不进查询断言，只打印。"""
    root = tmp_path_factory.mktemp("perf-tasks")
    path = root / "forward.db"
    database = Database(path=path, migrations_dir=default_migrations_dir("center_forward"))
    database.migrate()
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        started = time.perf_counter()
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO task (task_id, request_id, client_id, device_id, conn_id, action,"
            " params_redacted_json, params_md5, status, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    f"task-{number:07d}",
                    f"req-{number:07d}",
                    "perf-client",
                    f"dev-{number % 1000:04d}",
                    f"conn-{number % 100:03d}",
                    "tcp_probe",
                    "{}",
                    "0" * 32,
                    "succeeded",
                    f"2026-01-{1 + number // 86400 % 28:02d}T00:00:00.000Z",
                    "2026-02-01T00:00:00.000Z",
                )
                for number in range(1_000_000)
            ),
        )
        conn.execute("COMMIT")
        elapsed = time.perf_counter() - started
    finally:
        conn.close()
    print(f"[PERF-006] seeded 1000000 rows in {elapsed:.1f}s")
    return path


async def test_perf_006(million_task_db: Path) -> None:
    """PERF-006：页面任务列表 100 万行 keyset 分页，查询 < 1 s。"""
    database = Database(
        path=million_task_db, migrations_dir=default_migrations_dir("center_forward")
    )
    writer = SingleWriter(database, name="perf-006")
    await writer.start()
    try:
        audit = TaskAudit(writer)
        started = time.perf_counter()
        first = await audit.list_tasks(limit=50)
        first_ms = (time.perf_counter() - started) * 1000
        cursor = first["next_cursor"]
        assert isinstance(cursor, str) and cursor
        started = time.perf_counter()
        second = await audit.list_tasks(limit=50, cursor=cursor)
        second_ms = (time.perf_counter() - started) * 1000
    finally:
        await writer.close()

    conn = sqlite3.connect(million_task_db, isolation_level=None)
    try:
        plan = [
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM task"
                " ORDER BY created_at DESC, task_id DESC LIMIT 51"
            )
        ]
    finally:
        conn.close()

    print(
        f"[PERF-006] first_page={first_ms:.1f}ms second_page={second_ms:.1f}ms "
        f"rows={len(first['tasks'])}/{len(second['tasks'])} plan={plan}"
    )
    assert len(first["tasks"]) == 50
    assert len(second["tasks"]) == 50
    assert first_ms < 1000.0
    assert second_ms < 1000.0


__all__ = [
    "test_perf_002",
    "test_perf_003",
    "test_perf_004",
    "test_perf_005",
    "test_perf_006",
]
