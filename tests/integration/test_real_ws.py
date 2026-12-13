"""真实 WebSocket 链路（`archive/specs-r1-r6/.test-report-R2.md` 专项① 的回归防线）。

**为什么必须有这个文件**

R2 盲验收发现：真 center 进程起来后 `/ws/v1/client` 与 `/ws/v1/edge` 一律 404，
uvicorn 日志写着 `No supported WebSocket library detected`——
`pyproject.toml` 只声明了裸 `uvicorn>=0.30`，而裸 uvicorn 不含任何 WS 实现。

当时 929 条测试全绿却完全没发现，因为**它们全部走 `starlette.testclient` 的进程内
传输**：那层根本不经过 uvicorn 的协议栈，所以「缺 WS 库」这个故障对它不可见。
换句话说，在补上这个文件之前，测试通过完全不能代表「三端能连上」。

因此本文件刻意做到三条：

1. **不用 `TestClient`**：用 `uvicorn.Server` 在随机空闲端口起真正的 TCP 服务。
2. **不 mock transport**：客户端是 `websockets` 的异步客户端，走真实握手升级。
3. **失败信息要能定位**：连不上时区分「HTTP 404（路由/WS 库缺失）」与
   「握手失败（协议或鉴权）」，两者排查方向完全不同。

单条用例目标 < 15s（实测约 2s，其中大头是一次 argon2id 哈希）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn

from coglink.center.app import create_app
from coglink.common.config import CenterConfig
from coglink.common.credentials import Secret, hash_secret
from coglink.common.db import Database, default_migrations_dir
from coglink.common.ids import new_request_id, new_ulid
from coglink.common.time import utc_now_rfc3339

#: 起服务 + 两次握手的总预算。实测约 2s，给足余量但必须 <15s（验收要求）。
HANDSHAKE_TIMEOUT_S = 10.0

#: 缺 `websockets` 时，本文件应当在**用例内部**报出「缺依赖」，
#: 而不是在收集阶段 ImportError（那样连失败原因都看不清，exit=4）。
#: 因此 `websockets` 一律在函数内导入。
MISSING_WS_HINT = (
    "缺少 WebSocket 客户端库 websockets。"
    "pyproject 需要 uvicorn[standard] 或 websockets>=12；"
    "缺它时真服务上 /ws/v1/* 全部 404，而进程内测试仍然全绿。"
)

CLIENT_ID = "client-real-ws"
CLIENT_TOKEN = "client-real-token-0001"
EDGE_ID = "edge-real-ws"
DEVICE_SECRET = "edge-real-secret-0001"


def center_config(tmp_path: Path) -> CenterConfig:
    """与 `tests/conftest.py` 同口径的最小 center 配置。

    不 import `conftest`：`tests` 不是包，靠 rootdir 注入 `sys.path` 才能 import，
    这种隐式依赖在 `-k` 单独跑某个文件时会碎。
    """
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


def _free_port() -> int:
    """挑一个当前空闲的端口。绑 0 让内核分配，立刻释放再交给 uvicorn。

    有极小的窗口期被别人抢走；真发生时会以「连不上」失败而不是静默通过，
    所以这里不做重试——静默重试会把「端口真的起不来」伪装成偶发。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _seed_principals(db_path: Path) -> None:
    """落一个控制端与一个 edge 的身份。

    `secret_hash` 必须用生产同一个 `hash_secret`（argon2id）：注册路径是
    「按 entity_id 取出哈希再 verify」，用指纹或 sha256 写进去必然 `ok=false`，
    那样测到的就不是真实鉴权路径。
    """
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


def _register_frame(*, role: str, entity_id: str, secret: str) -> str:
    return json.dumps(
        {
            "type": "register",
            "request_id": new_request_id(),
            "role": role,
            "entity_id": entity_id,
            "secret": secret,
            "protocol": 1,
            "capabilities": ["tcp_probe"] if role == "edge" else [],
            "client_version": "1.0.0",
        }
    )


@contextlib.asynccontextmanager
async def _running_center(tmp_path: Path) -> AsyncIterator[str]:
    """起一个真的 uvicorn 服务器，yield 形如 `ws://127.0.0.1:PORT` 的基地址。

    用 `lifespan="on"`：center 的迁移与单写者都在 lifespan 里初始化，
    关掉它就等于测一个没建库的空壳。
    """
    _seed_principals(tmp_path / "forward.db")
    Database(
        path=tmp_path / "admin.db", migrations_dir=default_migrations_dir("center_admin")
    ).migrate()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(center_config(tmp_path)),
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="on",
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        # 等 `started` 置位，而不是 sleep 一个拍脑袋的秒数。
        deadline = asyncio.get_running_loop().time() + HANDSHAKE_TIMEOUT_S
        while not server.started:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"uvicorn 在 {HANDSHAKE_TIMEOUT_S}s 内没有进入 started 状态")
            await asyncio.sleep(0.01)
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError):
            # 服务端正常退出会关监听；给 5s 收拾，超时说明有连接没断干净。
            await asyncio.wait_for(serving, timeout=5)


async def _register_over_real_ws(base_url: str, *, path: str, frame: str) -> dict[str, object]:
    """连上去发 register，拿第一帧。失败时把「404」与「握手失败」分开报。"""
    try:
        import websockets
        from websockets.exceptions import InvalidStatus, WebSocketException
    except ImportError as exc:  # pragma: no cover - 只在依赖缺失时走到
        raise AssertionError(MISSING_WS_HINT) from exc

    url = f"{base_url}{path}"
    try:
        async with websockets.connect(url, open_timeout=HANDSHAKE_TIMEOUT_S) as ws:
            await ws.send(frame)
            raw = await asyncio.wait_for(ws.recv(), timeout=HANDSHAKE_TIMEOUT_S)
    except InvalidStatus as exc:
        # HTTP 层就把升级拒了：99% 是路由没注册，或 uvicorn 缺 WS 库。
        raise AssertionError(
            f"{url} 的 WS 升级被 HTTP 拒绝（status={exc.response.status_code}）。"
            "若为 404，先查 pyproject 是否声明了 uvicorn[standard] / websockets——"
            "裸 uvicorn 不含 WS 实现，真服务上所有 /ws/v1/* 都会 404。"
        ) from exc
    except (TimeoutError, OSError, WebSocketException) as exc:
        raise AssertionError(
            f"{url} 握手失败（{type(exc).__name__}: {exc}）。"
            "这是连接层/协议层问题，不是 404——查端口是否可达、服务是否真的在监听。"
        ) from exc

    payload = json.loads(raw)
    assert isinstance(payload, dict), f"第一帧必须是 JSON 对象，实际 {raw!r}"
    return payload


def test_real_ws_client_endpoint_registers(tmp_path: Path) -> None:
    """真实 TCP 上，`/ws/v1/client` 能升级成 WS 并完成 register。

    这条用例存在的唯一目的：让「缺 WS 运行时依赖」这种故障**在 CI 里红**。
    它一旦通过，说明 `uvicorn[standard]`（或 websockets）确实装上了——
    这正是 929 条进程内测试无法证明的事。
    """

    async def scenario() -> dict[str, object]:
        async with _running_center(tmp_path) as base_url:
            return await _register_over_real_ws(
                base_url,
                path="/ws/v1/client",
                frame=_register_frame(role="client", entity_id=CLIENT_ID, secret=CLIENT_TOKEN),
            )

    payload = asyncio.run(scenario())

    assert payload["type"] == "registered", f"第一帧应是 registered，实际 {payload}"
    assert payload["ok"] is True, f"注册应当成功，实际 {payload}"
    # `05` §二：registered 带 request_id 回写，且与请求同一个（ERR-002）。
    assert isinstance(payload.get("request_id"), str)
    assert str(payload["request_id"]).startswith("req-")


def test_real_ws_edge_endpoint_registers(tmp_path: Path) -> None:
    """同一个真实服务上，`/ws/v1/edge` 也能握手成功。

    单独一条而不是与 client 合并：两个端点是两个 `@router.websocket` 注册，
    曾经出现过「一个挂上了、另一个拼错路径」的情况，合在一起测会互相掩盖。
    """

    async def scenario() -> dict[str, object]:
        async with _running_center(tmp_path) as base_url:
            return await _register_over_real_ws(
                base_url,
                path="/ws/v1/edge",
                frame=_register_frame(role="edge", entity_id=EDGE_ID, secret=DEVICE_SECRET),
            )

    payload = asyncio.run(scenario())

    assert payload["type"] == "registered", f"第一帧应是 registered，实际 {payload}"
    assert payload["ok"] is True, f"edge 注册应当成功，实际 {payload}"


def test_uvicorn_has_a_websocket_implementation() -> None:
    """直接钉住运行依赖：uvicorn 必须能解析出一个 WS 协议实现。

    比连服务更快、也更直接——故障信息是「缺库」，而不是「连不上」。

    **这条用例的覆盖范围要说清楚**：缺 `websockets` 时，`uvicorn` 在导入期就会
    探测并深度 import，`import coglink.center.app` 本身会失败，整个测试套件在
    收集阶段就 exit=4（已实测）。换句话说「依赖丢了」这种故障根本轮不到这条用例
    来报——它真正防的是另一种更隐蔽的情况：`websockets` 装着，但 uvicorn 因为
    版本不匹配解析不出实现（此时导入能过、真连接会 404）。两者互补，不是重复。
    """
    from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol

    assert AutoWebSocketsProtocol is not None, (
        "uvicorn 找不到任何 WS 协议实现：pyproject 需要 uvicorn[standard] 或 websockets。"
        "缺它时真服务上 /ws/v1/* 全部 404，而进程内测试仍然全绿。"
    )
