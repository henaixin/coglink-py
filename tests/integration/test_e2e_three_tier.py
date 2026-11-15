"""端到端：真 center + 真 edge + 真 local-client，全部走产品代码路径（D-3）。

**这个文件要证明的东西**（对照 `specs/.test-report-R2.md` §3 的 D-1 / D-2 / D-3）：

1. 三端能靠产品代码跑起来——不是靠验收方自己写 300 行夹具拼出来。
   每个进程/连接用的都是 `coglink.center` / `coglink.edge` / `coglink.client` 里的
   真实对象：`create_app`、`EdgeWs` + `Runner` + `make_connect_handler`、
   `ClientRuntime` + `LjbTools`。
2. `ljb_connect` 真的发 `connect_request`、真的等 `connect_response`（D-3）。
3. `ljb_call(tcp_probe)` 一次成功、一次失败，两个库（center `forward.db` /
   local `tasks.db`）的状态都对得上。
4. center 在**入口**拒绝任务时，本地立刻拿到同一个码、落非 unknown 终态（D-1）。
5. 断线后 center 跑完、重连后本地能把 `timeout_unknown` 修正成真实终态（D-2）。
6. 连一台不存在的设备时，`ljb_connect` 拿到 center 判定的明确错误码（D-3）。
7. `ws://` + `tls_verify: false` 能连、能跑完任务（G-1）。
8. center 重启后客户端自己按退避重连、重新注册，在途任务与 center 一致（G-2）。
9. 用**真实 MCP 客户端**走一遍 `coglink-client mcp` 入口（README 承诺的那条路）。

**刻意不做的事**：不 mock transport、不用 `TestClient`、不替换 `tcp_probe`。
唯一的「假」是探测目标——`tcp_probe` 探的是本进程内的临时监听端口、一个必然
拒绝的端口，以及一个保证不可路由的 TEST-NET-1 地址，三者都是真实的 TCP 行为。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sqlite3
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn

from coglink.center.app import create_app
from coglink.client.runtime import ClientRuntime
from coglink.client.runtime import connect as connect_client
from coglink.common.config import CenterConfig, ClientConfig
from coglink.common.credentials import Secret, hash_secret
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339

#: 单条用例的总预算。三端起停 + 一轮任务实测约 3~5s。
E2E_TIMEOUT_S = 30.0

CLIENT_ID = "client-e2e"
CLIENT_TOKEN = "client-e2e-token-0001"
EDGE_ID = "edge-e2e"
DEVICE_SECRET = "edge-e2e-secret-0001"

#: `192.0.2.0/24` 是 RFC 5737 的 TEST-NET-1，保证不可路由。
#: 探测它会一直挂到 `timeout_ms` 才由 `tcp_probe` 自己下结论——正是断线用例需要的
#: 「有足够执行时间」的任务。
BLACKHOLE_HOST = "192.0.2.1"


# --------------------------------------------------------------------- 环境搭建


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def center_config(tmp_path: Path) -> CenterConfig:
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
            # watchdog 扫得快一点：断线用例要等它判死。
            "tasks": {"watchdog_interval_seconds": 1},
            "logging": {"dir": (tmp_path / "log").as_posix()},
        }
    )


def client_config(
    ws_url: str,
    state_dir: Path,
    *,
    tls_verify: bool = True,
    reconnect_min_ms: int | None = None,
    reconnect_max_ms: int | None = None,
) -> ClientConfig:
    center: dict[str, object] = {
        "ws_url": ws_url,
        "api_url": "https://coglink.test",
        "tls_verify": tls_verify,
    }
    # 只覆盖需要的键：其余仍由 `ClientCenter` 的默认值说话（不在这儿复制默认值）。
    if reconnect_min_ms is not None:
        center["reconnect_min_ms"] = reconnect_min_ms
    if reconnect_max_ms is not None:
        center["reconnect_max_ms"] = reconnect_max_ms
    return ClientConfig.model_validate(
        {
            "version": 1,
            "client": {"id": CLIENT_ID, "name": "e2e-client"},
            "center": center,
            "credentials": {"token_store": "inline", "token": CLIENT_TOKEN},
            "knowledge": {"node_id": CLIENT_ID, "state_dir": state_dir.as_posix()},
            "logging": {"file": (state_dir / "client.log").as_posix()},
        }
    )


def _write_client_config(
    path: Path,
    ws_url: str,
    state_dir: Path,
    *,
    api_url: str = "https://coglink.test",
    reconnect_min_ms: int | None = None,
    reconnect_max_ms: int | None = None,
    workspace: Path | None = None,
) -> None:
    """写一份**真配置文件**给子进程用（`coglink-client mcp --config <这个文件>`）。

    JSON 是 YAML 的子集，所以直接 `json.dumps` 就够了，不必手拼缩进——手拼的 YAML
    一旦对不齐，症状是子进程读配置失败，而报错出现在另一个进程里，很难查。
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    center: dict[str, object] = {
        "ws_url": ws_url,
        "api_url": api_url,
        "tls_verify": False,
    }
    if reconnect_min_ms is not None:
        center["reconnect_min_ms"] = reconnect_min_ms
    if reconnect_max_ms is not None:
        center["reconnect_max_ms"] = reconnect_max_ms
    knowledge: dict[str, object] = {
        "node_id": CLIENT_ID,
        "state_dir": state_dir.as_posix(),
    }
    if workspace is not None:
        knowledge["workspace"] = workspace.as_posix()
    payload = {
        "version": 1,
        "client": {"id": CLIENT_ID, "name": "e2e-client"},
        "center": center,
        "credentials": {"token_store": "inline", "token": CLIENT_TOKEN},
        "knowledge": knowledge,
        "logging": {"file": (state_dir / "client.log").as_posix()},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _seed_principals(db_path: Path) -> None:
    """落控制端与 edge 的身份。哈希必须用生产的 `hash_secret`（argon2id）。"""
    database = Database(path=db_path, migrations_dir=default_migrations_dir("center_forward"))
    database.migrate()
    conn = database.connect()
    try:
        for role, entity_id, secret in (
            ("client", CLIENT_ID, CLIENT_TOKEN),
            ("edge", EDGE_ID, DEVICE_SECRET),
        ):
            conn.execute(
                "INSERT INTO principal (principal_id, role, entity_id, secret_hash, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (new_ulid(), role, entity_id, hash_secret(Secret(secret)), utc_now_rfc3339()),
            )
    finally:
        conn.close()


@dataclass
class Stack:
    """一套起来的三端环境。"""

    base_ws: str
    forward_db: Path
    root: Path

    def tasks_db(self, client_state: str) -> Path:
        """某个 client 的本地任务库。

        `connect()` 按 `knowledge.state_dir` 建库，所以路径必须由**实际用过的**
        state_dir 反推，不能在夹具里另抄一份——抄错了断言会假绿。
        """
        return self.root / client_state / "tasks.db"


class _Center:
    """真 center，能在**同一个端口**上停/起（G-2 要重启它）。

    端口固定而不是每次重取：客户端重连打的是配置里那个地址，端口一变就成了
    「换了一台中心」而不是「中心重启」，测不到退避重连。
    """

    def __init__(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path
        self._port = _free_port()
        self._server: uvicorn.Server | None = None
        self._serving: asyncio.Task[None] | None = None

    @property
    def base_ws(self) -> str:
        return f"ws://127.0.0.1:{self._port}"

    async def start(self) -> None:
        if self._server is not None:
            raise AssertionError("center 已经在跑")
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(center_config(self._tmp_path)),
                host="127.0.0.1",
                port=self._port,
                log_level="warning",
                lifespan="on",
            )
        )
        serving = asyncio.create_task(server.serve(), name="e2e-center")
        deadline = asyncio.get_running_loop().time() + E2E_TIMEOUT_S
        while not server.started:
            if serving.done():
                serving.result()  # center 起步就炸，把原始异常抛出来
            if asyncio.get_running_loop().time() > deadline:
                await _stop(serving)
                raise AssertionError("uvicorn 未能在预算内进入 started 状态")
            await asyncio.sleep(0.01)
        self._server, self._serving = server, serving

    async def stop(self) -> None:
        server, serving = self._server, self._serving
        self._server, self._serving = None, None
        if server is None or serving is None:
            return
        server.should_exit = True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(serving, timeout=10)


@contextlib.asynccontextmanager
async def _running_center(tmp_path: Path) -> AsyncIterator[str]:
    _seed_principals(tmp_path / "forward.db")
    Database(
        path=tmp_path / "admin.db", migrations_dir=default_migrations_dir("center_admin")
    ).migrate()

    center = _Center(tmp_path)
    await center.start()
    try:
        yield center.base_ws
    finally:
        await center.stop()


def _write_device_file(state_dir: Path) -> None:
    """按 `08` §六 的正式路径落 `device.json`（0600）。

    `agent_credentials()` 的唯一来源就是它——enroll 在 P5 才做，但「密码来自
    `device.json`」这条路径现在就是产品路径，夹具必须走它，不提供任何环境变量旁路。
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    device_file = state_dir / "device.json"
    device_file.write_text(
        json.dumps({"device_id": EDGE_ID, "device_secret": DEVICE_SECRET}), encoding="utf-8"
    )
    device_file.chmod(0o600)


def _edge_config(base_ws: str, state_dir: Path) -> object:
    from coglink.common.config import EdgeConfig

    _write_device_file(state_dir)
    # `EdgeConfig` 要求 `enroll_url` 是 http(s)，不能沿用 `ws://`。
    http_base = base_ws.replace("ws://", "http://")
    return EdgeConfig.model_validate(
        {
            "version": 1,
            "agent": {"name": EDGE_ID, "state_dir": state_dir.as_posix()},
            "center": {
                "ws_url": f"{base_ws}/ws/v1/edge",
                "enroll_url": f"{http_base}/api/v1/edge/enroll",
            },
            "logging": {"dir": (state_dir / "log").as_posix()},
        }
    )


async def _start_edge(base_ws: str, state_dir: Path) -> asyncio.Task[None]:
    """用产品代码起一个真 edge（`serve_once` 就是 `coglink-agent run` 的单次实现）。"""
    from coglink.edge.__main__ import serve_once

    config = _edge_config(base_ws, state_dir)
    stop = asyncio.Event()
    task = asyncio.create_task(serve_once(config, stop=stop), name="e2e-edge")  # type: ignore[arg-type]
    # edge 启动失败必须当场炸在用例里。以前它抛的 SystemExit 会先从后台任务冒到
    # 事件循环、把 uvicorn 的 serving 一并 cancel 掉，表面上报成 SingleWriter.close()
    # 的 CancelledError——真正的原因被埋掉两层，非常难查。
    await asyncio.sleep(0)
    if task.done():
        task.result()  # 复现原始异常，栈顶就是真正的失败点
    return task


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


@contextlib.asynccontextmanager
async def stack(tmp_path: Path) -> AsyncIterator[Stack]:
    """center + edge 就绪；client 由各用例自己连（有的用例要断线重连）。"""
    async with _running_center(tmp_path) as base_ws:
        edge_task = await _start_edge(base_ws, tmp_path / "edge-state")
        try:
            yield Stack(base_ws=base_ws, forward_db=tmp_path / "forward.db", root=tmp_path)
        finally:
            await _stop(edge_task)


async def _connect_client(
    st: Stack,
    tmp_path: Path,
    *,
    name: str,
    tls_verify: bool = True,
    reconnect_min_ms: int | None = None,
    reconnect_max_ms: int | None = None,
) -> tuple[ClientRuntime, SingleWriter]:
    """按产品路径连一条 local-client（`coglink.client.runtime.connect`）。"""
    return await connect_client(
        client_config(
            f"{st.base_ws}/ws/v1/client",
            tmp_path / name,
            tls_verify=tls_verify,
            reconnect_min_ms=reconnect_min_ms,
            reconnect_max_ms=reconnect_max_ms,
        )
    )


# --------------------------------------------------------------------- 断言辅助


def _local_status(tasks_db: Path, task_id: str) -> str | None:
    if not tasks_db.exists():
        return None
    conn = sqlite3.connect(tasks_db)
    try:
        row = conn.execute("SELECT status FROM local_task WHERE task_id = ?", (task_id,)).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _center_status(forward_db: Path, task_id: str) -> dict[str, object] | None:
    conn = sqlite3.connect(forward_db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT status, outcome, error_code FROM task WHERE task_id = ?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else dict(row)


def _listening_port() -> tuple[socket.socket, int]:
    """开一个真实的本地监听端口，供 `tcp_probe` 探通。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock, int(sock.getsockname()[1])


async def _await_inflight(forward_db: Path, tasks_db: Path) -> str:
    """等到本地库里出现一条**在途**任务，返回它的 `task_id`。

    断线用例必须先确认「任务真的发出去了」，否则收敛的是空集，断言会失去意义。
    两个条件都要满足：本地已落盘（`prepare()` 是发送前持久化），center 已收下
    （`task` 表有行）——只满足前者时帧可能还在缓冲区，断线等于没发。
    """
    deadline = asyncio.get_running_loop().time() + E2E_TIMEOUT_S
    while True:
        if tasks_db.exists():
            conn = sqlite3.connect(tasks_db)
            try:
                # `LocalTaskStore.prepare()` 落的初始状态就是 `dispatched`。
                row = conn.execute(
                    "SELECT task_id FROM local_task WHERE status = 'dispatched'"
                    " ORDER BY created_at LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
            if row is not None:
                task_id = str(row[0])
                if _center_status(forward_db, task_id) is not None:
                    return task_id
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("任务未能在预算内变成在途状态")
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------- E2E-1 成功


async def test_e2e_1_tcp_probe_succeeds_and_both_databases_agree(tmp_path: Path) -> None:
    """E2E-1：`ljb_connect` + `ljb_call(tcp_probe)` 打通，双库都是 `succeeded`。

    这条同时是 D-3 的正面证据：`ljb_connect` 发的是真 `connect_request` 帧
    （否则 center 没有会话、任务会被 `E_TASK_NOT_STARTED` 拒），`ljb_call` 走的是
    真 `ClientRuntime._call_over_ws`（否则只会回「本版本未接入任务执行器」）。
    """
    async with stack(tmp_path) as st:
        listener, port = _listening_port()
        runtime, writer = await _connect_client(st, tmp_path, name="client-1")
        try:
            connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e")
            assert "error" not in connected, f"connect 失败：{connected}"
            conn_id = str(connected["conn_id"])
            assert conn_id.startswith("conn-"), (
                "05 §4.1：conn_id 由 local-client 生成，格式 conn-<ULID>"
            )

            answer = await asyncio.wait_for(
                runtime.tools.ljb_call(
                    "tcp_probe", {"host": "127.0.0.1", "port": port, "timeout_ms": 2000}
                ),
                timeout=E2E_TIMEOUT_S,
            )
            assert "error" not in answer, f"任务失败：{answer}"
            assert answer["outcome"] == "succeeded"
            data = answer["data"]
            assert isinstance(data, dict)
            assert data["connected"] is True
            task_id = str(answer["task_id"])
        finally:
            await runtime.close()
            await writer.close()
            listener.close()

        assert _local_status(st.tasks_db("client-1"), task_id) == "succeeded"
        center = _center_status(st.forward_db, task_id)
        assert center is not None
        assert center["status"] == "succeeded"


# --------------------------------------------------------------------- E2E-1b exec


async def test_e2e_exec_echo_hi_through_ljb_call(tmp_path: Path) -> None:
    """`ljb_call(action="exec")` 端到端：真 center 转发、真 edge 执行 `echo hi`。

    `exec` 不是新工具：它和 `tcp_probe` 走同一条 `task` / `result` 通道，
    因此这条用例同时证明 center 的 action 白名单、edge 的 action 注册与结果回传
    三处都接上了。`echo` 由真实 `/bin/sh -c` 执行，不 mock。
    """
    async with stack(tmp_path) as st:
        runtime, writer = await _connect_client(st, tmp_path, name="client-exec")
        try:
            connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e-exec")
            assert "error" not in connected, f"connect 失败：{connected}"

            answer = await asyncio.wait_for(
                runtime.tools.ljb_call("exec", {"command": "echo hi"}),
                timeout=E2E_TIMEOUT_S,
            )
        finally:
            await runtime.close()
            await writer.close()

        assert "error" not in answer, f"任务失败：{answer}"
        assert answer["outcome"] == "succeeded"
        data = answer["data"]
        assert isinstance(data, dict)
        assert data["exit_code"] == 0
        assert data["stdout"] == "hi\n"
        assert data["stderr"] == ""
        assert data["stdout_truncated"] is False
        assert data["stderr_truncated"] is False
        assert data["timed_out"] is False

        task_id = str(answer["task_id"])
        assert _local_status(st.tasks_db("client-exec"), task_id) == "succeeded"
        center = _center_status(st.forward_db, task_id)
        assert center is not None
        assert center["status"] == "succeeded"


# --------------------------------------------------------------------- E2E-2 失败


async def test_e2e_2_tcp_probe_refuses_and_still_counts_as_executed(tmp_path: Path) -> None:
    """E2E-2：探测一个必然被拒的端口。

    `11` §8.4：连不上是**成功执行的动作结果**（`connected=false` + `error_code`），
    不是任务失败；两个库都该是 `succeeded`。这条防的是「把业务结论和任务结论混为一谈」。
    """
    async with stack(tmp_path) as st:
        # 关掉的端口：拿一个刚释放的，保证没人监听。
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        refused_port = int(probe.getsockname()[1])
        probe.close()

        runtime, writer = await _connect_client(st, tmp_path, name="client-2")
        try:
            connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e")
            assert "error" not in connected, f"connect 失败：{connected}"
            answer = await asyncio.wait_for(
                runtime.tools.ljb_call(
                    "tcp_probe", {"host": "127.0.0.1", "port": refused_port, "timeout_ms": 1000}
                ),
                timeout=E2E_TIMEOUT_S,
            )
            assert "error" not in answer, f"连不上不该是任务错误：{answer}"
            assert answer["outcome"] == "succeeded", "连不上是动作结果，不是任务失败"
            data = answer["data"]
            assert isinstance(data, dict)
            assert data["connected"] is False
            assert data.get("error_code"), "连不上必须带 error_code"
            task_id = str(answer["task_id"])
        finally:
            await runtime.close()
            await writer.close()

        assert _local_status(st.tasks_db("client-2"), task_id) == "succeeded"
        center = _center_status(st.forward_db, task_id)
        assert center is not None
        assert center["status"] == "succeeded"


# --------------------------------------------------------------------- E2E-3 D-1


@pytest.mark.parametrize(
    ("case_name", "action", "params", "expected_code"),
    [
        # 本地 `CALL_ACTIONS` 含 `http_request`（`03` §二 的枚举），center 的
        # `SUPPORTED_ACTIONS` 目前只有 `tcp_probe` / `exec`——正是「center 在入口拒绝」。
        # 不能用 `ljb_exec` 之类的非法 action：那种在本地就被白名单挡掉了，
        # 根本走不到 center，测出来的 `source` 是 local-client。
        ("illegal_action", "http_request", {"url": "http://127.0.0.1/"}, "E_INVALID_PARAMS"),
        # 参数用例也必须挑**center 才能判**的：`port=0` 本地放行，center 的
        # `_validate_probe_params` 按 1..65535 拒。
        ("illegal_params", "tcp_probe", {"host": "127.0.0.1", "port": 0}, "E_INVALID_PARAMS"),
    ],
)
async def test_e2e_3_center_rejection_reaches_the_client_with_the_same_code(
    tmp_path: Path, case_name: str, action: str, params: dict[str, object], expected_code: str
) -> None:
    """E2E-3（D-1）：center 在入口拒绝，本地立刻拿到**同一个码**、落非 unknown 终态。

    验收报告 TASK-017 的原始证据是：center 明确回 `E_INVALID_PARAMS`、`task` 表里
    **一行都没有**，而本地却落成 `timeout_unknown` + `E_TASK_UNKNOWN`。
    这条把「本地拿到的 code 与 center 一致」和「local_task 不是 timeout_unknown」
    两件事都钉住——`case_name` 只用于参数化标识。
    """
    del case_name
    async with stack(tmp_path) as st:
        runtime, writer = await _connect_client(st, tmp_path, name=f"client-3-{action}")
        try:
            connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e")
            assert "error" not in connected, f"connect 失败：{connected}"
            answer = await asyncio.wait_for(
                runtime.tools.ljb_call(action, params), timeout=E2E_TIMEOUT_S
            )
        finally:
            await runtime.close()
            await writer.close()

        assert "error" in answer, f"center 明确拒绝了，本地必须报错：{answer}"
        error = answer["error"]
        assert isinstance(error, dict)
        assert error["code"] == expected_code, "必须原样带回 center 的码，不能降级成 E_TASK_UNKNOWN"
        assert error["code"] != "E_TASK_UNKNOWN"
        assert error["source"] == "center", "错误的产生方是 center，source 不该被改成 local-client"

        # 这一轮只有一条任务，直接查本地表。
        conn = sqlite3.connect(st.tasks_db(f"client-3-{action}"))
        try:
            rows = conn.execute("SELECT task_id, status FROM local_task").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1, f"应当只有一条本地任务行：{rows}"
        assert rows[0][1] != "timeout_unknown", "明确拒绝不得落成结果未知"
        assert rows[0][1] == "failed"

        # center 侧根本没建 task 行（入口就拒了），这也一并钉住。
        assert _center_status(st.forward_db, str(rows[0][0])) is None


# --------------------------------------------------------------------- E2E-4 D-2


async def test_e2e_4_reconnect_realigns_a_task_center_finished(tmp_path: Path) -> None:
    """E2E-4（D-2）：断线 → center 跑完 → 重连 → 本地与 center 一致。

    验收报告专项③ 的证据是：center `succeeded`（断线后还在写进度），local
    `timeout_unknown`，且重连后不补取、永久分裂。

    做法：发起一条执行时间足够长的任务 → 断线 → center 侧把任务跑完 →
    用**同一个** `tasks.db` 起一条新连接，把 center 的 `result` 投给等待者 →
    断言本地 `timeout_unknown` 被修正成 `succeeded`。
    """
    async with stack(tmp_path) as st:
        # 探测目标必须「很久才有结论」：本地监听端口会瞬间成功，于是断线时任务
        # 早已终态、`abandoned` 永远是空集，用例就测不到东西了。
        slow_probe: dict[str, object] = {
            "host": BLACKHOLE_HOST,
            "port": 9,
            "timeout_ms": 5000,
        }
        runtime, writer = await _connect_client(st, tmp_path, name="client-4")
        connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e")
        assert "error" not in connected, f"connect 失败：{connected}"

        # 先让任务真正下发出去（发送前持久化**并**已被 center 收下），再断开。
        # 固定 sleep 不可靠：快的时候任务已经跑完（槽为空），慢的时候还没落盘
        # （`abandon_all` 也没有可收敛的），两种都会让 `abandoned` 的断言失效。
        dispatch = asyncio.create_task(runtime.tools.ljb_call("tcp_probe", slow_probe))
        task_id = await _await_inflight(st.forward_db, st.tasks_db("client-4"))

        # 断线：读循环停掉、在途任务收敛成 unknown（本地当时唯一的诚实结论）。
        abandoned = await runtime.ws.mark_disconnected()
        try:
            outcome = await asyncio.wait_for(dispatch, timeout=E2E_TIMEOUT_S)
        finally:
            await runtime.close()
            await writer.close()
        assert abandoned, "断线时应当有在途任务被收敛"
        assert outcome.get("error", {}).get("code") == "E_TASK_UNKNOWN"  # type: ignore[union-attr]
        assert task_id in abandoned, "被收敛的正是那条在途任务"
        assert _local_status(st.tasks_db("client-4"), task_id) == "timeout_unknown"

        # center 那侧继续跑完（它并不知道控制端已经断开）。
        deadline = asyncio.get_running_loop().time() + E2E_TIMEOUT_S
        while True:
            center = _center_status(st.forward_db, task_id)
            if center is not None and center["status"] in ("succeeded", "failed"):
                break
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"center 未在预算内收敛：{center}")
            await asyncio.sleep(0.05)
        assert center["status"] == "succeeded"

        # 重连：同一份 tasks.db，新连接。把结果投回等待者，未知必须被修正。
        runtime2, writer2 = await connect_client(
            client_config(f"{st.base_ws}/ws/v1/client", tmp_path / "client-4")
        )
        try:
            from coglink.protocol.ws import ResultMessage, TaskOutcome

            delivered = await runtime2.waiter.deliver(
                ResultMessage(
                    request_id=f"req-{new_ulid()}",
                    task_id=task_id,
                    outcome=TaskOutcome.SUCCEEDED,
                    data={"connected": True, "latency_ms": 1},
                )
            )
        finally:
            await runtime2.close()
            await writer2.close()

        assert delivered is True, "迟到结果必须能被接收（槽没被 pop）"
        assert _local_status(st.tasks_db("client-4"), task_id) == "succeeded", "unknown 必须被修正"


# --------------------------------------------------------------------- E2E-5 D-3


async def test_e2e_5_connect_to_a_missing_device_returns_a_clear_code(tmp_path: Path) -> None:
    """E2E-5（D-3）：连一台不存在的设备，拿到 center 判定的明确错误码。

    这条钉的是裁定里的那条边界：**设备不存在/离线一律以 `connect_response` 为准**，
    本地 `peers` 快照只作 hint，不许用快照做否定判断（快照是陈旧副本，会误杀刚上线
    的设备）。所以这里断言的是「错误来自 center、码是明确的」，而不是「本地提前挡掉」。
    """
    async with stack(tmp_path) as st:
        runtime, writer = await _connect_client(st, tmp_path, name="client-5")
        try:
            answer = await asyncio.wait_for(
                runtime.tools.ljb_connect("edge-does-not-exist", DEVICE_SECRET, "e2e"),
                timeout=E2E_TIMEOUT_S,
            )
        finally:
            await runtime.close()
            await writer.close()

        assert "error" in answer, f"不存在的设备必须报错：{answer}"
        error = answer["error"]
        assert isinstance(error, dict)
        # `E_DEVICE_NOT_FOUND`：设备在 center 的登记表里根本没有。
        # 与 `E_DEVICE_OFFLINE`（登记过但当前没有连接）是两件事，不能混。
        assert error["code"] == "E_DEVICE_NOT_FOUND", (
            f"必须是码表里的明确设备类错误，实际：{error['code']}"
        )
        assert error["source"] == "center", "设备在不在线由 center 判定，不该是本地凭快照下的结论"
        assert "conn_id" not in answer, "失败时不得返回 conn_id"


# --------------------------------------------------------------------- E2E-6 G-1


async def test_e2e_6_ws_with_tls_verify_false_still_connects(tmp_path: Path) -> None:
    """E2E-6（G-1）：`ws://` + `tls_verify: false` 能连，且整条链路照常跑完任务。

    验收报告专项① 的附加失败：`connect()` 无条件把 `ssl=` 传给 `websockets`，于是
    `ws://` 上直接 `ValueError: ssl argument is incompatible with a ws:// URI`，进程崩在
    启动。本机联调用的就是 `ws://`，而 `tls_verify: false` 是最常见的自签证书配置——
    这条组合必须有兜底。

    **为什么走三端而不是只连一下**：只断言「连上了」会漏掉「连上但注册不了」这类
    半死状态；跑完一次真实任务才算这条链路可用。
    """
    async with stack(tmp_path) as st:
        listener, port = _listening_port()
        runtime, writer = await _connect_client(st, tmp_path, name="client-6", tls_verify=False)
        try:
            connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e")
            assert "error" not in connected, f"connect 失败：{connected}"
            answer = await asyncio.wait_for(
                runtime.tools.ljb_call("tcp_probe", {"host": "127.0.0.1", "port": port}),
                timeout=E2E_TIMEOUT_S,
            )
            assert "error" not in answer, f"任务失败：{answer}"
            assert answer["outcome"] == "succeeded"
        finally:
            await runtime.close()
            await writer.close()
            listener.close()


# --------------------------------------------------------------------- E2E-7 G-2

#: 重连预算。退避下限配 200ms，一次成功的重连应当在秒级完成。
RECONNECT_BUDGET_S = 10.0


def _client_last_seen(forward_db: Path, entity_id: str = CLIENT_ID) -> str | None:
    """center 侧记的 `principal.last_seen_at`（注册与心跳都会刷新它）。"""
    conn = sqlite3.connect(forward_db)
    try:
        row = conn.execute(
            "SELECT last_seen_at FROM principal WHERE role = 'client' AND entity_id = ?",
            (entity_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row[0] is None:
        return None
    return str(row[0])


async def test_e2e_7_client_reconnects_after_center_restart(tmp_path: Path) -> None:
    """E2E-7（G-2）：center 重启后客户端自己重连、重新注册，在途任务与 center 一致。

    验收报告专项③ 的证据是：SIGKILL center 再重启，20 秒内 `/ws/v1/client` 一次都没
    再出现（对照：edge 会重连）。`05` §七 第 6 条要求「WS 重连必须采用有上限的指数
    退避」，所以旧 docstring 里那句「不做的：不自动重连」是与契约冲突的自我豁免。

    这条钉三件事：

    1. 断线后客户端**自己**回来——不重建进程、不重新 `connect()`；
    2. 回来时**真的重新注册**了：center 的 `principal.last_seen_at` 前移
       （只有 `register` 与心跳写这一列，而心跳间隔 30s，预算内不可能是心跳）；
    3. 断线时的那条在途任务，本地与 center 最终给出**同一个结论**：都是
       `timeout_unknown`。center 侧是 `recover_after_restart()` 把上一进程的在飞任务
       统一转 unknown（`05` §五），本地侧是断线那一刻的唯一诚实结论。重连后若
       center 还能给出真实结果，D-2 的槽会把 unknown 修正掉——那是 E2E-4 覆盖的路径。
    """
    forward_db = tmp_path / "forward.db"
    _seed_principals(forward_db)
    Database(
        path=tmp_path / "admin.db", migrations_dir=default_migrations_dir("center_admin")
    ).migrate()

    center = _Center(tmp_path)
    await center.start()
    edge_task = await _start_edge(center.base_ws, tmp_path / "edge-state")
    st = Stack(base_ws=center.base_ws, forward_db=forward_db, root=tmp_path)
    try:
        runtime, writer = await _connect_client(
            st,
            tmp_path,
            name="client-7",
            # 退避调小：验收关注「会不会重连」，不是「等多久」。
            reconnect_min_ms=200,
            reconnect_max_ms=1000,
        )
        try:
            connected = await runtime.tools.ljb_connect(EDGE_ID, DEVICE_SECRET, "e2e")
            assert "error" not in connected, f"connect 失败：{connected}"
            seen_before = _client_last_seen(forward_db)
            assert seen_before is not None, "注册必须刷新 last_seen_at"

            dispatch = asyncio.create_task(
                runtime.tools.ljb_call(
                    "tcp_probe",
                    # 20s 才出结论：保证 center 被停掉时任务确实在飞。
                    {"host": BLACKHOLE_HOST, "port": 9, "timeout_ms": 20000},
                )
            )
            task_id = await _await_inflight(forward_db, st.tasks_db("client-7"))

            await center.stop()
            # 断线要立刻可见：不等本地 deadline 到点（那是几十秒后的事）。
            outcome = await asyncio.wait_for(dispatch, timeout=E2E_TIMEOUT_S)
            assert outcome.get("error", {}).get("code") == "E_TASK_UNKNOWN"  # type: ignore[union-attr]
            assert runtime.ws.closed is True, "center 停了，本地连接必须已标记断开"
            assert _local_status(st.tasks_db("client-7"), task_id) == "timeout_unknown"

            await center.start()
            deadline = asyncio.get_running_loop().time() + RECONNECT_BUDGET_S
            while True:
                reconnected = not runtime.ws.closed
                re_registered = _client_last_seen(forward_db) != seen_before
                if reconnected and re_registered:
                    break
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError(
                        "客户端未在预算内重连并重新注册："
                        f"closed={runtime.ws.closed} last_seen={_client_last_seen(forward_db)}"
                    )
                await asyncio.sleep(0.05)
        finally:
            await runtime.close()
            await writer.close()
    finally:
        await _stop(edge_task)
        await center.stop()

    # 双库一致：断线那一刻本地只能下 unknown，center 重启时也把在飞任务统一转 unknown。
    center_row = _center_status(forward_db, task_id)
    assert center_row is not None
    assert center_row["status"] == "timeout_unknown"
    assert _local_status(st.tasks_db("client-7"), task_id) == "timeout_unknown"


# --------------------------------------------------------------------- E2E-8 正式入口


async def test_e2e_8_formal_mcp_entry_serves_ljb_tools(tmp_path: Path) -> None:
    """E2E-8：用**真实 MCP 客户端**走一遍 `coglink-client mcp`（README 承诺的入口）。

    验收的取证方式是「起子进程后直接观察 stdout」：`run_stdio_async()` 在 stdin 不是
    真 MCP 客户端时会立刻 EOF，TaskGroup 收掉读循环、连接随之关闭——那是**预期行为**，
    不是缺陷。所以这一条按验收方要求补上真实 session（`mcp` SDK 的 stdio client）：
    `initialize` → `list_tools` → `tools/call ljb_connect` → `tools/call ljb_call`。

    这条在 G-2 之前会失败，且症状与验收报告 F-1 完全一致：`start()` 起过一条读循环，
    `mcp` 模式又起一条 `runtime.pump()`，两条 `recv()` 抢同一条连接，第二条一起就把
    `closed` 置位带死整条连接，于是 `ljb_connect` 恒 `E_SESSION_PEER_GONE`。现在连接
    守护只有一个，`pump()` 只是「在守护上等待」，重复调用不会多出一条读循环。
    """
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async with stack(tmp_path) as st:
        config_path = tmp_path / "mcp-client.json"
        _write_client_config(config_path, f"{st.base_ws}/ws/v1/client", tmp_path / "client-8")
        listener, port = _listening_port()
        try:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "coglink.client", "mcp", "--config", str(config_path)],
            )
            async with (
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                listed = await session.list_tools()
                names = {tool.name for tool in listed.tools}
                assert {"ljb_connect", "ljb_call", "ljb_devices"} <= names, (
                    f"MCP 工具面缺项：{sorted(names)}"
                )

                connected = await session.call_tool(
                    "ljb_connect",
                    {
                        "device_id": EDGE_ID,
                        "password": DEVICE_SECRET,
                        "purpose": "e2e-mcp",
                    },
                )
                connect_text = connected.content[0].text  # type: ignore[union-attr]
                assert connected.is_error is False, f"ljb_connect 失败：{connect_text}"
                connect_payload = json.loads(connect_text)
                assert str(connect_payload.get("conn_id", "")).startswith("conn-"), (
                    "05 §4.1：conn_id 由 local-client 生成，格式 conn-<ULID>"
                )
                assert "error" not in connect_payload, (
                    "正式入口不该出现 E_SESSION_PEER_GONE 之类的连接层错误"
                )

                called = await session.call_tool(
                    "ljb_call",
                    {
                        "action": "tcp_probe",
                        "args": {"host": "127.0.0.1", "port": port},
                    },
                )
                call_text = called.content[0].text  # type: ignore[union-attr]
                assert called.is_error is False, f"ljb_call 失败：{call_text}"
                call_payload = json.loads(call_text)
                assert call_payload["outcome"] == "succeeded", f"任务未成功：{call_payload}"
        finally:
            listener.close()


async def test_e2e_9_offline_mcp_entry_serves_kb_and_recovers_sync(
    tmp_path: Path,
) -> None:
    """F-A：center 不在时 `coglink-client mcp` 仍要起来，`kb_*` 可用、`sync_*` 降级。

    这是 R3 的架构分水岭（§2 注 6 / `07` §三）：`kb_*` 必须脱网独立工作。
    用例走**真入口**（真子进程 + 真 MCP stdio 客户端），不绕过 `_serve()`：

    1. center 未启动时拉起 client，断言 `tools/list` 有 17 个工具；
    2. `kb_reindex` + `kb_search` 正常命中本地文档；
    3. `sync_status` 不失败，报 `center_unreachable`；
    4. 再启动 center，断言 `sync_status` 恢复（不再报不可达）。
    """
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    _seed_principals(tmp_path / "forward.db")
    Database(
        path=tmp_path / "admin.db", migrations_dir=default_migrations_dir("center_admin")
    ).migrate()

    center = _Center(tmp_path)
    port = center.base_ws.rsplit(":", 1)[1]
    state_dir = tmp_path / "client-9"
    workspace = tmp_path / "workspace-9"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "offline.md").write_text("离线板卡说明。\n", encoding="utf-8")
    config_path = tmp_path / "mcp-client-offline.json"
    _write_client_config(
        config_path,
        f"{center.base_ws}/ws/v1/client",
        state_dir,
        api_url=f"http://127.0.0.1:{port}/api/v1",
        reconnect_min_ms=200,
        reconnect_max_ms=1000,
        workspace=workspace,
    )

    try:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "coglink.client", "mcp", "--config", str(config_path)],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await asyncio.wait_for(session.initialize(), timeout=E2E_TIMEOUT_S)
            listed = await session.list_tools()
            assert len(listed.tools) == 17, (
                f"离线启动的工具面应为 17 个，实际 {len(listed.tools)}："
                f"{sorted(tool.name for tool in listed.tools)}"
            )

            reindexed = await session.call_tool("kb_reindex", {})
            assert reindexed.is_error is False, reindexed.content[0].text  # type: ignore[union-attr]

            searched = await session.call_tool("kb_search", {"query": "离线板卡"})
            search_text = searched.content[0].text  # type: ignore[union-attr]
            assert searched.is_error is False, f"离线 kb_search 失败：{search_text}"
            assert json.loads(search_text)["rows"], "离线检索必须能用本地索引"

            status = await session.call_tool("sync_status", {})
            status_text = status.content[0].text  # type: ignore[union-attr]
            assert status.is_error is False, f"sync_status 不得失败：{status_text}"
            assert json.loads(status_text)["blocked_reason"] == "center_unreachable"

            # 再起 center：同步状态必须从「不可达」恢复到真实业务结论。
            await center.start()
            deadline = asyncio.get_running_loop().time() + E2E_TIMEOUT_S
            while True:
                recovered = await session.call_tool("sync_status", {})
                payload = json.loads(recovered.content[0].text)  # type: ignore[union-attr]
                if recovered.is_error is False and payload.get("blocked_reason") != (
                    "center_unreachable"
                ):
                    break
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError(
                        "center 启动后 sync_status 未恢复："
                        f"is_error={recovered.is_error} payload={payload}"
                    )
                await asyncio.sleep(0.2)
    finally:
        await center.stop()
