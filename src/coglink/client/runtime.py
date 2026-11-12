"""local-client 运行时：把 WS 连接、任务等待者与 5 个 `ljb_*` 工具接起来（D-3）。

这是 R2-P2 里唯一一处「知道全部零件怎么装」的地方。此前每个零件单独都可测，
但产品里**没有任何一处**把 `ClientWs` + `TaskWaiter` + `LjbTools` 组装到一起：
`LjbTools()` 的 `executor` 恒为 `None`，`ljb_connect` 只改本地内存表、不发
`connect_request`，于是真进程里 `ljb_call` 永远回「本版本未接入任务执行器」。
验收报告 D-3 记的就是这件事。

装配后的两条链路：

- `ljb_connect` → `connect_request` 帧 → center 转 edge → `connect_response` 回来
  → 本地会话置 `ready`。**设备在不在线由 center 判定**，本地快照只作 hint。
- `ljb_call` → `waiter.prepare()`（发送前落盘）→ `send_task()` → 读循环把 `result`
  交给等待者 / 把 `error` 交给 `waiter.fail()`（D-1）→ 返回统一形状。

**不做的**：不自动重连（`reconnect` 由调用方决定要不要重连一条**新**连接）、
不补传、不重试任务。

**TLS**：`tls_verify=false` 时只在 `wss://` 下构造关闭校验的 `SSLContext`。
`websockets` 对 `ws://` 传 `ssl=` 会直接抛 `ValueError: ssl argument is incompatible
with a ws:// URI`——本机联调用的就是 `ws://`，这条组合必须有兜底（G-1）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
from collections.abc import Mapping
from typing import Final

import websockets

from coglink.client.mcp_server import LjbTools
from coglink.client.tasks import LocalTaskStore
from coglink.client.waiter import TaskWaiter
from coglink.client.ws import (
    ClientConnectionError,
    ClientWs,
    FrameSocket,
    WebsocketsAdapter,
    new_task_message,
)
from coglink.common.config import ClientConfig
from coglink.common.db import SingleWriter
from coglink.common.ids import new_request_id
from coglink.common.log import get_logger
from coglink.protocol.errors import RETRYABLE, ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import WsMessageType

logger = get_logger(__name__)

#: 等 `connect_response` 的超时。取 `center.connect_timeout_ms`，不给则用这个。
DEFAULT_CONNECT_TIMEOUT_S: Final = 10.0

#: `ljb_call` 未指定时沿用的默认值（`03` §1.4 / `11` §2.1）。
DEFAULT_HEARTBEAT_MS: Final = 30000
DEFAULT_DEADLINE_MS: Final = 1800000
DEFAULT_STALE_TTL_MS: Final = 65000


class ClientRuntimeError(Exception):
    """运行时层错误（连接没起来、应答超时等）。带统一错误对象。"""

    def __init__(self, error: ErrorObject) -> None:
        super().__init__(error.message)
        self.error = error


class ClientRuntime:
    """一条已注册的控制端连接 + 它的工具面。

    生命周期由调用方管理：`open()` → 用 `tools` → `close()`。
    """

    def __init__(self, config: ClientConfig, *, socket: FrameSocket, writer: SingleWriter) -> None:
        self.config = config
        self._socket = socket
        store = LocalTaskStore(writer)
        self.waiter = TaskWaiter(store)
        self.ws = ClientWs(socket=socket, waiter=self.waiter)
        #: `conn_id → 等待中的 connect_response`。`connect_response` 帧按 `conn_id`
        #: 配对（`05` §4.1），与任务那条路径（按 `request_id`）不同的键，所以单开一张表。
        self._conn_waits: dict[str, asyncio.Future[dict[str, object]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self.tools = LjbTools(
            connect_executor=self._connect_over_ws,
            executor=self._call_over_ws,
        )

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        """注册并把读循环挂起来。注册失败直接抛，不带着半死连接继续。"""
        await self.ws.register(
            entity_id=self.config.client.id,
            secret=self._client_token(),
            client_version=_client_version(),
        )
        await self._refresh_snapshot()
        # 读循环必须走 `pump()`，不能是 `ws.receive_loop()`：只有前者认识
        # `connect_response`。以前起的是后者的等价物，于是 `connect_request` 发出去了、
        # edge 也回了，应答却在本地被当成「未知帧」丢掉——`ljb_connect` 只能干等超时。
        self._reader = asyncio.create_task(self.pump(), name="coglink-client-reader")

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
            self._reader = None
        for future in self._conn_waits.values():
            if not future.done():
                future.set_exception(ClientRuntimeError(_closed_error()))
                # 消费掉，避免 GC 时报「exception was never retrieved」。
                future.exception()
        self._conn_waits.clear()

    # ---------------------------------------------------------------- 帧路由

    async def pump(self) -> None:
        """跑读循环（`coglink-client mcp` 与 `start()` 的主循环就是它）。

        读循环需要认识 `connect_response`，而 `ClientWs.on_frame` 只处理任务类帧，
        所以在外面套一层：先按 `connect_response` 试配对，其余原样交给 `ClientWs`。

        断开语义与 `ClientWs.receive_loop` 一致：异常退出即「连接已断」，
        由 `mark_disconnected()` 把在途任务按 D-2 收敛（槽不 pop，重连后可修正）。
        """
        try:
            while True:
                frame = await self.ws.receive_raw()
                await self._route(frame)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 断开是常态，收尾走 mark_disconnected
            logger.warning("控制端读循环结束（连接已关闭）")
        finally:
            await self.ws.mark_disconnected()

    async def _route(self, frame: dict[str, object]) -> None:
        if frame.get("type") == WsMessageType.CONNECT_RESPONSE:
            conn_id = frame.get("conn_id")
            future = self._conn_waits.pop(str(conn_id), None) if conn_id else None
            if future is not None and not future.done():
                future.set_result(frame)
                return
            logger.warning("收到未配对的 connect_response", conn_id=conn_id)
            return
        await self.ws.on_frame(frame)

    # ---------------------------------------------------------------- connect

    async def _connect_over_ws(
        self, conn_id: str, device_id: str, password: str, purpose: str
    ) -> dict[str, object]:
        """发 `connect_request` 并等 `connect_response`（`05` §4.1 的完整往返）。"""
        if self.ws.closed:
            return {"error": _closed_error().to_wire()}
        request_id = new_request_id()
        future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
        self._conn_waits[conn_id] = future
        await self.ws.send_frame(
            {
                "type": WsMessageType.CONNECT_REQUEST,
                "request_id": request_id,
                "conn_id": conn_id,
                "device_id": device_id,
                "password": password,
                "purpose": purpose,
            }
        )
        try:
            frame = await asyncio.wait_for(future, self._connect_timeout_s())
        except TimeoutError:
            self._conn_waits.pop(conn_id, None)
            # 不新造错误码：`E_UNAVAILABLE` 是码表里「暂时不可用、可重试」的既有语义。
            return {
                "error": ErrorObject(
                    code=ErrorCode.E_UNAVAILABLE,
                    message="等待 connect_response 超时",
                    retryable=RETRYABLE[ErrorCode.E_UNAVAILABLE],
                    source=ErrorSource.LOCAL_CLIENT,
                    request_id=request_id,
                    hint="设备可能刚刚掉线，稍后重试或先 ljb_devices 确认在线",
                ).to_wire()
            }

        if frame.get("conn_id") != conn_id:
            # `05` §4.1：`connect_response` 必须回同一个 `conn_id`。对不上说明配对错乱，
            # 宁可明确报错也不认这条应答——认了等于把会话挂到别人身上。
            return {
                "error": ErrorObject(
                    code=ErrorCode.E_INTERNAL,
                    message="connect_response 的 conn_id 与请求不一致",
                    retryable=False,
                    source=ErrorSource.LOCAL_CLIENT,
                    request_id=request_id,
                ).to_wire()
            }
        raw_error = frame.get("error")
        if isinstance(raw_error, Mapping):
            # center 明确拒绝：原样带回它的码与 retryable，不重新包装。
            return {"error": dict(raw_error)}
        if frame.get("ok") is not True:
            return {"error": _closed_error().to_wire()}
        return {"conn_id": conn_id, "ok": True}

    def _connect_timeout_s(self) -> float:
        return self.config.center.connect_timeout_ms / 1000

    # ---------------------------------------------------------------- call

    async def _call_over_ws(
        self, conn_id: str, action: str, args: dict[str, object], timeouts: dict[str, object]
    ) -> dict[str, object]:
        """`ljb_call` 的真实下发：发送前落盘 → 发帧 → 等结果 / 等错误（D-1）。"""
        if self.ws.closed:
            return {
                "error": ErrorObject(
                    code=ErrorCode.E_TASK_NOT_STARTED,
                    message="任务未下发：连接已断开",
                    retryable=True,
                    source=ErrorSource.LOCAL_CLIENT,
                    request_id=str(timeouts.get("request_id") or new_request_id()),
                    hint="重新连接后再发起任务",
                ).to_wire()
            }

        message = new_task_message(
            conn_id=conn_id,
            action=action,
            params=args,
            heartbeat_interval_ms=_positive_int(
                timeouts.get("heartbeat_interval_ms"), DEFAULT_HEARTBEAT_MS
            ),
            deadline_ms=_positive_int(timeouts.get("deadline_ms"), DEFAULT_DEADLINE_MS),
            stale_ttl_ms=_positive_int(timeouts.get("stale_ttl_ms"), DEFAULT_STALE_TTL_MS),
        )
        # 发送前持久化（TASK-004）：这一步落盘失败就不该发帧。
        await self.waiter.prepare(
            task_id=message.task_id,
            request_id=message.request_id,
            action=action,
            params=args,
        )
        try:
            await self.ws.send_task(message)
        except ClientConnectionError as exc:
            self.waiter.forget(message.task_id)
            return {"error": exc.error.to_wire()}

        outcome = await self.waiter.wait(
            message.task_id,
            request_id=message.request_id,
            # 本地等待窗口比 center 的 deadline 略长：让 center 的 watchdog 先下结论，
            # 本地少抢一次「谁先说 unknown」。两边结论同为 `E_TASK_UNKNOWN`，先到的算。
            timeout_seconds=message.deadline_ms / 1000 + 5,
        )
        self.waiter.release(message.task_id)
        if outcome.error is not None:
            return {"error": outcome.error.to_wire()}
        result = outcome.result
        assert result is not None  # noqa: S101 - arrived 为真时 result 必在
        if result.error is not None:
            # `ResultMessage` 自带 `error` 字段，本地收敛出来的 `unknown` 就走这条路
            # （`abandon_all()` 会把它塞进去）。以前这里只取 task_id/outcome/data，
            # 于是「结果未知」被当成一条成功返回：`outcome=unknown`、`data=None`、
            # 连 `error` 都没有，调用方根本看不出这是失败。
            return {"error": result.error.to_wire()}
        return {
            "task_id": result.task_id,
            "outcome": result.outcome.value,
            "data": result.data,
        }

    # ---------------------------------------------------------------- 设备快照

    async def _refresh_snapshot(self) -> None:
        """把注册时收到的 `peers` 快照装进工具面。

        **只作 hint**：`ljb_connect` 的在线判断以 center 的 `connect_response` 为准
        （D-3 裁定），快照陈旧时会误杀刚上线的设备。
        """
        self.tools.snapshot.replace(self.ws.peers)

    def sync_snapshot(self) -> None:
        """读循环收到新的 `peers_update` 后同步一次（由 `pump` 之外的调用方触发）。"""
        self.tools.snapshot.replace(self.ws.peers)

    # ---------------------------------------------------------------- 凭据

    def _client_token(self) -> str:
        token = self.config.credentials.token
        if token is None:
            raise ClientRuntimeError(
                ErrorObject(
                    code=ErrorCode.E_AUTH_UNAUTHORIZED,
                    message="配置里没有 client_token，无法注册",
                    retryable=False,
                    source=ErrorSource.LOCAL_CLIENT,
                    request_id=new_request_id(),
                    hint="按 11 §2.1 设置 credentials.token（keyring / file / inline）",
                )
            )
        return token.get_secret_value()


def _closed_error() -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_SESSION_PEER_GONE,
        message="控制端连接已断开",
        retryable=True,
        source=ErrorSource.LOCAL_CLIENT,
        request_id=new_request_id(),
        hint="重新启动控制端或重新连接后再试",
    )


def _positive_int(value: object, fallback: int) -> int:
    """取一个正整数时间参数；非整数/非正数一律退回默认值。

    工具面已经校验过入参类型，这里再守一道是因为 `timeouts` 是 `dict[str, object]`，
    调用方可以塞任何东西进来——宁可回退到契约默认值，也不让 `int()` 抛给读循环。
    """
    if isinstance(value, bool):  # bool 是 int 的子类，单独挡住
        return fallback
    if isinstance(value, int) and value > 0:
        return value
    return fallback


def _client_version() -> str:
    from coglink import __version__

    return __version__


def ssl_context_for(ws_url: str, tls_verify: bool) -> ssl.SSLContext | None:
    """按 `ws_url` 的 scheme 决定要不要自带 `SSLContext`（G-1）。

    - `ws://`：**永远**返回 `None`。`websockets` 收到 `ws://` + `ssl=` 会抛
      `ValueError: ssl argument is incompatible with a ws:// URI`——本机联调就是
      `ws://`，以前无条件传 `ssl=` 会让任何 `tls_verify: false` 的配置直接崩在启动。
    - `wss://` + `tls_verify: true`：`None`，用库默认校验（`05` §二 末条：默认不允许
      关闭校验）。
    - `wss://` + `tls_verify: false`：返回关掉校验的上下文，并记一条告警。
    """
    if not ws_url.lower().startswith("wss://"):
        return None
    if tls_verify:
        return None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    logger.warning("已按配置关闭 center TLS 证书校验（center.tls_verify=false）")
    return context


async def connect(config: ClientConfig) -> tuple[ClientRuntime, SingleWriter]:
    """建一条已注册的连接，返回运行时与写者（调用方负责关）。"""
    from pathlib import Path

    from coglink.common.db import Database

    state_dir = Path(config.knowledge.state_dir).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)
    database: Database = LocalTaskStore.database(state_dir)
    database.migrate()
    writer = SingleWriter(database, name="coglink-client-tasks")
    await writer.start()

    ssl_context = ssl_context_for(config.center.ws_url, config.center.tls_verify)
    url = config.center.ws_url
    timeout = config.center.connect_timeout_ms / 1000
    # `ssl` 只在 wss:// + tls_verify=false 时才出现：ws:// 传这个关键字是 websockets
    # 的非法组合（G-1）。
    if ssl_context is None:
        connection = await websockets.connect(url, open_timeout=timeout, ping_interval=None)
    else:
        connection = await websockets.connect(
            url, ssl=ssl_context, open_timeout=timeout, ping_interval=None
        )
    # `websockets` 的连接收发 str/bytes，不是 `FrameSocket`；适配在这一层做，
    # 让 `ClientWs` 只认协议、不认库（与 edge 入口同构）。
    runtime = ClientRuntime(config, socket=WebsocketsAdapter(connection), writer=writer)
    try:
        await runtime.start()
    except Exception:
        await connection.close()
        await writer.close()
        raise
    return runtime, writer


def dump(payload: dict[str, object]) -> str:
    """命令行输出用：中文字段不转义。"""
    return json.dumps(payload, ensure_ascii=False)


__all__ = [
    "ClientRuntime",
    "ClientRuntimeError",
    "connect",
    "dump",
    "ssl_context_for",
]
