"""local-client 运行时：把 WS 连接、任务等待者与 5 个 `ljb_*` 工具接起来（D-3）。

这是 R2-P2 里唯一一处「知道全部零件怎么装」的地方。此前每个零件单独都可测，
但产品里**没有任何一处**把 `ClientWs` + `TaskWaiter` + `LjbTools` 组装到一起：
`LjbTools()` 的 `executor` 恒为 `None`，`ljb_connect` 只改本地内存表、不发
`connect_request`，于是真进程里 `ljb_call` 永远回「本版本未接入任务执行器」。

装配后的三条链路：

- `ljb_connect` → `connect_request` 帧 → center 转 edge → `connect_response` 回来
  → 本地会话置 `ready`。**设备在不在线由 center 判定**，本地快照只作 hint。
- `ljb_call` → `waiter.prepare()`（发送前落盘）→ `send_task()` → 读循环把 `result`
  交给等待者 / 把 `error` 交给 `waiter.fail()`（D-1）→ 返回统一形状。
- 断线 → `mark_disconnected()`（在途任务收敛成 `timeout_unknown`，槽留着）→
  按有上限的指数退避重连 → 重新 `register` → 继续读。

**重连是契约要求**：`05` §七 第 6 条「对 HTTP 5xx 和 WS 重连必须采用有上限的指数
退避」。下限/上限取 `center.reconnect_min_ms` / `center.reconnect_max_ms`（`11` §2.1）。
重连成功后不新造任何帧：在途任务靠 D-2 的槽与 `revise_timeout_unknown()` 对齐，
`result` 帧本来就带 `task_id`，center 按正常路径重投即可。

**不做的**：不补传（断线期间不缓存任务，`outbox` 属 P5-03）、不自动重试任务
（TASK-003：`retryable=true` 才允许重试，且由调用方决定）。

**TLS**：`tls_verify=false` 时只在 `wss://` 下构造关闭校验的 `SSLContext`。
`websockets` 对 `ws://` 传 `ssl=` 会直接抛 `ValueError: ssl argument is incompatible
with a ws:// URI`——本机联调用的就是 `ws://`，这条组合必须有兜底（G-1）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
from collections.abc import Awaitable, Callable, Mapping
from typing import Final

import websockets

from coglink.client.kb_tools import KbTools
from coglink.client.mcp_server import LjbTools
from coglink.client.sync_tools import SyncTools
from coglink.client.tasks import LocalTaskStore
from coglink.client.waiter import TaskWaiter
from coglink.client.ws import (
    ClientConnectionError,
    ClientWs,
    ClosableFrameSocket,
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

#: 造一条新连接。重连要的是「和首次连接一模一样的连接」，所以把这段逻辑交出去，
#: 而不是让运行时自己拼 `websockets.connect` 的参数（那样 ssl 判定会被抄第二份）。
SocketConnector = Callable[[], Awaitable[ClosableFrameSocket]]


class ClientRuntimeError(Exception):
    """运行时层错误（连接没起来、应答超时等）。带统一错误对象。"""

    def __init__(self, error: ErrorObject) -> None:
        super().__init__(error.message)
        self.error = error


class _DetachedSocket:
    """尚未连上 center 时的占位 socket。

    `ClientWs` 需要一个可发送/接收的对象；离线启动时没有真实连接，但 `kb_*` 必须
    照常可用。任何试图收发帧的路径都按「连接已断开」失败（`ws.closed` 也会被置位、
    提前拦住），不会伪装成一条活连接。
    """

    def send_json(self, payload: object) -> None:
        raise ClientConnectionError(_closed_error())

    async def receive_json(self) -> dict[str, object]:
        raise ClientConnectionError(_closed_error())

    async def aclose(self) -> None:
        return None


class ClientRuntime:
    """一条已注册（或正在重连）的控制端连接 + 它的工具面。

    生命周期由调用方管理：`start()` → 用 `tools` → `close()`。
    **`start()` 不要求 center 可达**：初始连接失败时连接状态标为断开，后台守护按
    有上限的指数退避继续重连，`kb_*` 与本地状态照常可用。
    """

    def __init__(
        self,
        config: ClientConfig,
        *,
        socket: ClosableFrameSocket | None,
        writer: SingleWriter,
        connector: SocketConnector | None = None,
    ) -> None:
        self.config = config
        #: `None` 表示「初始连接没建立」——`connect()` 会在 center 不可达时这样构造，
        #: 由连接守护在后台重连。只有测试手工装配时才没有 connector。
        self._socket = socket
        self._connector = connector
        store = LocalTaskStore(writer)
        self.waiter = TaskWaiter(store)
        self.ws = ClientWs(
            socket=socket if socket is not None else _DetachedSocket(), waiter=self.waiter
        )
        #: `conn_id → 等待中的 connect_response`。`connect_response` 帧按 `conn_id`
        #: 配对（`05` §4.1），与任务那条路径（按 `request_id`）不同的键，所以单开一张表。
        self._conn_waits: dict[str, asyncio.Future[dict[str, object]]] = {}
        self._supervisor: asyncio.Task[None] | None = None
        self._closing = False
        # 本机会话不需要 WS：把真实 action 注册表注入工具面，`ljb_call` 的本机
        # 分支就地执行。延迟导入，避免 client 在导入期就拖进 edge 入口模块。
        from coglink.edge.__main__ import build_registry

        self.tools = LjbTools(
            connect_executor=self._connect_over_ws,
            executor=self._call_over_ws,
            local_registry=build_registry(
                serial_allow=config.serial.allow,
                serial_max_read=config.serial.max_read_bytes,
            ),
        )
        #: `kb_*` 与 `ljb_*` 共用同一个 MCP server，但**不共用连接**：这里只装本地
        #: 工作区与状态目录，工具本身没有任何 WS/HTTP 出口（`specs/R3-P3.md` 注 6）。
        self.kb_tools = KbTools.from_config(config)
        #: `sync_*` 走中心端的 `/api/v1/kb/*`，与 `ljb_*` 的 WS 是两条通道。
        self.sync_tools = SyncTools.from_config(config)

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        """注册并把连接守护挂起来。

        **初始连接失败不是启动失败**：没有 socket 时把连接状态标为断开，仍返回并启动
        后台重连（`specs/R3-P3.md` §2 注 6 / `07` §三 的架构分水岭）。有 socket 时按
        原路径完成一次 `register`；注册失败仍直接抛，避免带着错误凭据静默运行。

        之后的重连（含重新注册）由守护自己做，调用方不必操心。
        """
        if self._socket is None:
            self.ws.mark_closed()
        else:
            await self._register()
        self._supervisor = asyncio.create_task(self._supervise(), name="coglink-client-connection")

    async def _register(self) -> None:
        """在当前 socket 上走一次 `register` 往返。首次连接与每次重连都走这里。"""
        await self.ws.register(
            entity_id=self.config.client.id,
            secret=self._client_token(),
            client_version=_client_version(),
        )
        # 不在这里刷快照：`register()` 只读到 `registered` 帧，`peers` 还没进读循环。
        # 此时刷一次只会把空列表写成「刚取到」，`ljb_devices` 于是返回 stale=false，
        # 调用方无法区分「真的没有设备」和「还没拉到」。快照统一由 `_route()` 在
        # `peers` / `peers_update` 帧到达后同步。

    async def pump(self) -> None:
        """驱动连接直到终结（`coglink-client mcp` / `run` 的主循环）。

        现在它只是「在连接守护上等待」：读循环、断线收敛、退避重连都在守护里。
        以前这里自己跑读循环，于是 `mcp` 模式在 `start()` 已经起过一条读循环之后
        又起第二条，两条 `recv()` 抢同一条连接——第二条一起就死，还会把 `closed`
        置位带死整条连接。守护只有一个，无论调用方等几次都只有一条读循环。
        """
        supervisor = self._supervisor
        if supervisor is None:
            raise ClientRuntimeError(_closed_error())
        await supervisor

    async def _supervise(self) -> None:
        """读循环 + 断线收敛 + 有上限的指数退避重连（`05` §七 第 6 条）。"""
        while True:
            if not self.ws.closed:
                try:
                    await self._read_loop()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 断开是常态，不该让守护退出
                    logger.warning("控制端读循环结束（连接已断开）", detail=str(exc))
            await self._after_disconnect()
            if self._connector is None or self._closing:
                return
            await self._reconnect()

    async def _read_loop(self) -> None:
        while True:
            frame = await self.ws.receive_raw()
            await self._route(frame)

    async def _after_disconnect(self) -> None:
        """断线收尾：在途任务收敛成 unknown（D-2：槽不 pop），挂起的 connect 立刻失败。

        幂等：没有在途任务、没有挂起会话时是空操作，所以 `close()` 里可以再调一次。
        """
        await self.ws.mark_disconnected()
        self._fail_pending_connects(_closed_error())

    async def _reconnect(self) -> None:
        """按 `center.reconnect_min_ms` 起步、逐次翻倍、上限 `reconnect_max_ms` 重连。

        连上不等于可用：必须完成一次 `register` 才算回到「已注册」，否则中心端会
        把这条连接当成未认证的半开连接。注册失败按同一条退避继续，不重置计数——
        把「TCP 连上」当成成功会让「注册一直被拒」变成每 `min_ms` 一次的忙轮询。
        """
        delay_ms = self.config.center.reconnect_min_ms
        while not self._closing:
            await asyncio.sleep(delay_ms / 1000)
            delay_ms = min(delay_ms * 2, self.config.center.reconnect_max_ms)
            connector = self._connector
            if connector is None or self._closing:
                return
            try:
                socket = await connector()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 连不上就继续退避
                logger.warning("控制端重连失败，继续退避", detail=str(exc), next_delay_ms=delay_ms)
                continue

            previous = self._socket
            self._socket = socket
            self.ws.attach(socket)
            try:
                await self._register()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 注册被拒也走退避重试
                logger.warning("重连后注册失败，继续退避", detail=str(exc))
                self.ws.mark_closed()
                await _close_quietly(socket)
                continue

            await _close_quietly(previous)
            logger.info("已重新注册到 center", entity_id=self.config.client.id)
            return

    async def close(self) -> None:
        """收掉守护与连接。在途任务照样收敛成 unknown——进程要走了，这是唯一诚实的结论。"""
        self._closing = True
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is not None:
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor
        self.ws.mark_closed()
        await self._after_disconnect()
        await self.sync_tools.aclose()
        await _close_quietly(self._socket)

    def _fail_pending_connects(self, error: ErrorObject) -> None:
        """把还在等 `connect_response` 的调用立刻结束（断线时那帧不会来了）。"""
        for future in self._conn_waits.values():
            if not future.done():
                future.set_exception(ClientRuntimeError(error))
                # 消费掉，避免 GC 时报「exception was never retrieved」。
                future.exception()
        self._conn_waits.clear()

    # ---------------------------------------------------------------- 帧路由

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
        if frame.get("type") in (WsMessageType.PEERS, WsMessageType.PEERS_UPDATE):
            # `on_frame` 只更新 `ws` 内部状态；工具面必须跟着刷新，否则
            # `ljb_devices` 永远停在注册瞬间那份（空的）快照上。
            self.sync_snapshot()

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
        except ClientRuntimeError as exc:
            # 断线把这次等待结束了（`_fail_pending_connects`）：帧可能已发出、也可能没有，
            # 会话建立是幂等的重试动作，所以按可重试的会话错误回，不猜「已建立」。
            return {"error": exc.error.to_wire()}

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
            # MCP-003：失败 payload 顶层只允许 `error`。逐条结果（如 `op=batch`）
            # 由动作侧放进 `error.details.items`，这里不再附带 top-level `data`。
            return {"error": result.error.to_wire()}
        return {
            "task_id": result.task_id,
            "outcome": result.outcome.value,
            "data": result.data,
        }

    # ---------------------------------------------------------------- 设备快照

    def sync_snapshot(self) -> None:
        """把 `ws` 刚收到的 `peers` / `peers_update` 同步进工具面。

        **只由 `_route()` 在帧到达后触发**：注册瞬间读循环还没拿到 `peers`，
        提前同步会把空列表写成新鲜快照（R7 的 `stale=false` 缺陷）。
        """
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


def ssl_context_for(ws_url: str, tls_verify: bool) -> ssl.SSLContext | bool | None:
    """按 `ws_url` 的 scheme 决定要不要自带 `SSLContext`（G-1）。

    - `ws://`：**永远**返回 `None`。`websockets` 收到 `ws://` + `ssl=` 会抛
      `ValueError: ssl argument is incompatible with a ws:// URI`——本机联调就是
      `ws://`，以前无条件传 `ssl=` 会让任何 `tls_verify: false` 的配置直接崩在启动。
    - `wss://` + `tls_verify: true`：返回 `True`，让 `websockets` 建默认校验上下文。
      **不能返回 `None`**：新版 `websockets` 对 `wss://` + 显式 `ssl=None` 会抛
      `ValueError: ssl=None is incompatible with a wss:// URI`（R15 实测）。
    - `wss://` + `tls_verify: false`：返回关掉校验的上下文，并记一条告警。
    """
    if not ws_url.lower().startswith("wss://"):
        return None
    if tls_verify:
        return True
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    logger.warning("已按配置关闭 center TLS 证书校验（center.tls_verify=false）")
    return context


def _closed_error() -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_SESSION_PEER_GONE,
        message="控制端连接已断开",
        retryable=True,
        source=ErrorSource.LOCAL_CLIENT,
        request_id=new_request_id(),
        hint="控制端正在重连；确认 center 恢复后再试",
    )


async def _close_quietly(socket: ClosableFrameSocket | None) -> None:
    """关掉一条连接，失败不打断调用方（对端可能已经没了）。`None` 是离线启动的常态。"""
    if socket is None:
        return
    try:
        await socket.aclose()
    except Exception:  # noqa: BLE001 - 关不掉的连接不值得让重连/退出失败
        logger.warning("关闭控制端连接失败（忽略）")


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


async def _open_socket(config: ClientConfig) -> ClosableFrameSocket:
    """按配置建一条连接（首次连接与每次重连共用这一条路径）。

    `ssl` 只在 `wss://` 且 `tls_verify: false` 时才显式传入；`ws://` 传 `ssl=` 是
    `websockets` 的非法组合，会直接 `ValueError`（G-1）。
    """
    url = config.center.ws_url
    timeout = config.center.connect_timeout_ms / 1000
    context = ssl_context_for(url, config.center.tls_verify)
    if context is None:
        connection = await websockets.connect(url, open_timeout=timeout, ping_interval=None)
    else:
        connection = await websockets.connect(
            url, ssl=context, open_timeout=timeout, ping_interval=None
        )
    return WebsocketsAdapter(connection)


async def connect(config: ClientConfig) -> tuple[ClientRuntime, SingleWriter]:
    """建一条控制端连接，返回运行时与写者（调用方负责关）。

    **center 不可达不阻塞启动**：首次 `_open_socket` 失败时仍构造运行时（`socket=None`、
    `ws.closed=True`），由连接守护在后台按退避重连。`kb_*` 只读本地，因此离线时照常
    可用；`sync_*` 通过 HTTP 自己判断可达性并返回可读错误。这样 MCP 服务不会因为
    center 暂时停掉就起不来（R3 架构分水岭）。
    """
    from pathlib import Path

    from coglink.common.db import Database

    state_dir = Path(config.knowledge.state_dir).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)
    database: Database = LocalTaskStore.database(state_dir)
    database.migrate()
    writer = SingleWriter(database, name="coglink-client-tasks")
    await writer.start()

    socket: ClosableFrameSocket | None
    try:
        socket = await _open_socket(config)
    except asyncio.CancelledError:
        await writer.close()
        raise
    except Exception as exc:  # noqa: BLE001 - 任何连接层失败都只意味着「暂时离线」
        logger.warning(
            "初始连接 center 失败，控制端继续启动并在后台重连",
            detail=str(exc),
            ws_url=config.center.ws_url,
        )
        socket = None
    # 重连复用同一条装配路径：ssl 判定、超时、ping 策略都只有一份实现。
    runtime = ClientRuntime(
        config,
        socket=socket,
        writer=writer,
        connector=lambda: _open_socket(config),
    )
    try:
        await runtime.start()
    except Exception:
        await _close_quietly(socket)
        await writer.close()
        raise
    return runtime, writer


def dump(payload: dict[str, object]) -> str:
    """命令行输出用：中文字段不转义。"""
    return json.dumps(payload, ensure_ascii=False)


__all__ = [
    "ClientRuntime",
    "ClientRuntimeError",
    "SocketConnector",
    "connect",
    "dump",
    "ssl_context_for",
]
