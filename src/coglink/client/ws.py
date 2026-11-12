"""local-client 的 WS 连接与帧循环（P2-04：`05` §三、§四）。

这一层只做四件事：

1. **注册**：`register(role=client)`，收 `registered(ok=true)` 才算就绪；收到 `peers`
   快照时记**本地收到时刻**（§5 第 3 条：`fetched_at` 不进协议，「5 分钟 stale」
   由本地时钟与这个时刻比较得出）。
2. **分发业务帧**：`result` → `TaskWaiter.deliver()`；`progress` → 可选进度回调。
   客户端不推进任务状态机，只把结果交给等它的人。
3. **回 `ping`**：`05` §3.5 保活。
4. **断开时把在途任务收敛成 unknown**：客户端唯一「替用户下结论」的地方，且结论只能是
   `E_TASK_UNKNOWN`（下发后失联，`05` §五），不能是可重试。

**不做的**：不补传、不自动重试、不解释 `error` 之外的帧。**重连**由
`coglink.client.runtime` 的连接守护负责（`05` §七 第 6 条要求有上限的指数退避），
本模块只提供 `attach()` 让守护换掉底层连接——把重连策略塞进读循环会让「读一帧」
这件小事沾上退避状态。

`TaskWaiter.abandon_all()` 是本模块依赖的唯一扩展：断开时逐个把槽置成 unknown。
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Final, Protocol

from pydantic import BaseModel, SecretStr

from coglink.client.waiter import TaskWaiter
from coglink.common.ids import new_request_id, new_task_id
from coglink.common.log import get_logger
from coglink.common.time import utc_now
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import (
    PROTOCOL_VERSION,
    RegisterMessage,
    ResultMessage,
    TaskMessage,
    WsMessageType,
    WsRole,
)

logger = get_logger(__name__)

#: `05` §3.5：心跳间隔由服务端在 `registered` 里给出，未给时用这个。
DEFAULT_HEARTBEAT_MS: Final = 30000


class FrameSocket(Protocol):
    """收发 JSON 帧的最小接口。

    **同步与异步都接受**：生产环境的 `websockets` 客户端是协程，而 Starlette 的
    `WebSocketTestSession` 是同步方法（它跑在自己的 portal 线程里）。协议不规定这两者
    谁是谁，适配放在 `ClientWs._send` / `_recv` 里统一做——让调用方才决定用哪种 socket，
    比在 `ClientWs` 里假定一种、再给测试写一层包装干净。
    """

    def send_json(self, payload: object) -> object: ...

    def receive_json(self) -> object: ...


class ClosableFrameSocket(FrameSocket, Protocol):
    """能被主动关掉的 `FrameSocket`。

    重连时要先把旧连接收干净（否则每次断线都留一条半死连接），而 `FrameSocket` 只
    承诺收发两件事。分开写而不是给 `FrameSocket` 加方法：`WebSocketTestSession`
    这类测试替身没有 `aclose`，逼它实现等于给测试加无关负担。
    """

    async def aclose(self) -> None: ...


class ClientConnectionError(Exception):
    """注册失败或连接层被关掉。携带统一错误对象，便于上层原样回给工具调用方。"""

    def __init__(self, error: ErrorObject) -> None:
        super().__init__(error.message)
        self.error = error


class JsonTransport(Protocol):
    """`websockets` 连接里适配层实际用到的那两个方法。

    写结构化类型而不是 `websockets` 的具体连接类：适配层只需要 `send` / `recv`，
    绑死类型会把协议层和库版本捆在一起。
    """

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


class WebsocketsAdapter:
    """把 `websockets` 的客户端连接适配成 `FrameSocket`。

    `websockets` 收发的是 **str/bytes**，线上契约却是 UTF-8 JSON 文本帧（`05` §一）。
    以前 `ClientRuntime.connect()` 把裸连接直接当 `FrameSocket` 用，靠一个
    `# type: ignore[arg-type]` 压住了类型不匹配——真实运行时第一帧就炸
    `'ClientConnection' object has no attribute 'send_json'`。适配器是这条链路上
    唯一该知道「库与协议不是一回事」的地方。
    """

    def __init__(self, connection: JsonTransport) -> None:
        self._connection = connection

    async def send_json(self, payload: object) -> None:
        await self._connection.send(json.dumps(payload, ensure_ascii=False))

    async def receive_json(self) -> object:
        raw = await self._connection.recv()
        if isinstance(raw, bytes):
            raise ClientConnectionError(_local_error("只接受 UTF-8 JSON 文本帧"))
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ClientConnectionError(_local_error("对端发送的帧不是合法 JSON")) from exc
        return parsed

    async def aclose(self) -> None:
        await self._connection.close()


class ClientWs:
    """一条已注册/注册中的控制端连接。"""

    def __init__(
        self,
        *,
        socket: FrameSocket,
        waiter: TaskWaiter,
        on_progress: Callable[[str, str, int], Awaitable[None]] | None = None,
    ) -> None:
        self._socket = socket
        self._waiter = waiter
        self._on_progress = on_progress
        self._peers: list[dict[str, object]] = []
        self._peers_received_at: datetime | None = None
        self._heartbeat_ms = DEFAULT_HEARTBEAT_MS
        self._closed = False

    # ---------------------------------------------------------------- 只读

    @property
    def peers(self) -> list[dict[str, object]]:
        return list(self._peers)

    @property
    def peers_received_at(self) -> datetime | None:
        """本地收到 `peers` 的时刻（§5 第 3 条：不进协议字段）。"""
        return self._peers_received_at

    @property
    def heartbeat_interval_ms(self) -> int:
        return self._heartbeat_ms

    @property
    def closed(self) -> bool:
        return self._closed

    # ---------------------------------------------------------------- 发送

    async def _send(self, message: BaseModel) -> None:
        """发一帧。

        `model_dump(mode="json")` 会把 `SecretStr` 打成 `"**********"`——这是给日志用的
        掩码行为，**在线上把凭据抹掉就等于发了个错口令**。所以这里额外把 `SecretStr`
        字段按真实值写回：这类字段只有 `register.secret` 与 `connect_request.password`，
        且都只在本机内存里出现过一次，不进日志、不落盘（`05` §3.2）。
        """
        payload = message.model_dump(mode="json", exclude_none=True)
        for name, value in message:
            if isinstance(value, SecretStr):
                payload[name] = value.get_secret_value()
        result = self._socket.send_json(payload)
        if inspect.isawaitable(result):
            await result

    async def _recv(self) -> dict[str, object]:
        """读一帧。

        同步 socket（Starlette 的 `WebSocketTestSession`）**直接调用**，不进线程池：
        它本身就是 portal 转发、已经有自己的线程；再包一层 `to_thread` 只是把调用搬到
        第三个线程，而测试的「等帧超时」保护依赖主线程的 `signal.setitimer`，搬走就失效。
        """
        if inspect.iscoroutinefunction(self._socket.receive_json):
            raw = await self._socket.receive_json()
        else:
            raw = self._socket.receive_json()
        if not isinstance(raw, Mapping):
            raise ClientConnectionError(_local_error("对端发送的不是 JSON 对象"))
        return dict(raw)

    async def register(
        self, *, entity_id: str, secret: str, client_version: str
    ) -> dict[str, object]:
        """发 `register` 并等 `registered(ok=true)`。

        `ok=false` 或收到 `error` 帧都抛 `ClientConnectionError`——注册失败不是可继续
        运行的状态，静默降级只会让后续每个 `ljb_*` 工具都拿到一个莫名其妙的错误。
        """
        await self._send(
            RegisterMessage(
                request_id=new_request_id(),
                role=WsRole.CLIENT,
                entity_id=entity_id,
                secret=SecretStr(secret),
                protocol=PROTOCOL_VERSION,
                capabilities=[],
                client_version=client_version,
            )
        )
        frame = await self._recv()
        if frame.get("type") == WsMessageType.ERROR:
            raise ClientConnectionError(_error_from_frame(frame, "注册被拒绝"))
        if frame.get("type") != WsMessageType.REGISTERED:
            raise ClientConnectionError(_local_error("注册未被确认：收到意外的帧类型"))
        if frame.get("ok") is not True:
            raise ClientConnectionError(_error_from_frame(frame, "注册被拒绝"))
        heartbeat = frame.get("heartbeat_interval_ms")
        if isinstance(heartbeat, int) and heartbeat > 0:
            self._heartbeat_ms = heartbeat
        return frame

    async def send_task(self, message: TaskMessage) -> None:
        """发 `task`。**调用方必须先 `waiter.prepare()`**（发送前持久化）。

        连接已关闭时**不发**、也**不**登记：任务还没出去，结论只能是「未执行」，
        即 `E_TASK_NOT_STARTED`（可重试）——这正是 TASK-001 的分界。让它落成
        `timeout_unknown` 就把「没发出去」说成了「不知道执没执行」，会误导用户去现场核对。
        """
        if self._closed:
            raise ClientConnectionError(not_started_error(message.request_id))
        await self._send(message)

    async def send_frame(self, payload: dict[str, object]) -> None:
        """发一帧**非任务**业务帧（当前只有 `connect_request`，D-3）。

        为什么不复用 `send_task`：它带「发送前持久化」的语义与 `E_TASK_NOT_STARTED`
        守卫，而会话建立既不是任务、也不需要落盘。`connect_request` 里的密码是
        `SecretStr` 语义字段，这里显式按字典发，**不经过 `model_dump` 的掩码**——
        掩码是给日志用的，发到线上就成了错口令（`05` §二）。
        """
        if self._closed:
            raise ClientConnectionError(_local_error("连接已断开，无法发送帧"))
        result = self._socket.send_json(payload)
        if inspect.isawaitable(result):
            await result

    # ---------------------------------------------------------------- 收

    async def receive_raw(self) -> dict[str, object]:
        """只读一帧、不交给 `on_frame`。

        给「需要先看清帧类型再决定怎么处理」的调用方用：例如发完任务后要读到错误帧
        并原样上抛，而不是让它被 `on_frame` 记成一行 warning 就过去了。
        """
        return await self._recv()

    async def receive_one(self) -> dict[str, object]:
        """读一帧并交给 `on_frame`。公开方法，让调用方可以自己驱动循环节奏。

        `receive_loop()` 是「一直读到断开」，`receive_one()` 是「读一帧」——后者在
        测试里用得多，也让「先注册、再发任务、再读响应」这种显式时序写得出来。
        """
        frame = await self._recv()
        await self.on_frame(frame)
        return frame

    async def receive_loop(self) -> None:
        """一直读到对端关闭。`result` 交给等待者，`ping` 回 `pong`。"""
        try:
            while True:
                frame = await self._recv()
                await self.on_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 断开是常态，收尾交给 mark_disconnected
            logger.warning("控制端 WS 读循环结束（连接已关闭）")
        finally:
            self._closed = True

    async def on_frame(self, frame: dict[str, object]) -> None:
        """处理一帧。公开方法：单测直接喂帧，不必起真实连接。"""
        frame_type = frame.get("type")
        if frame_type == WsMessageType.PING:
            pong = self._socket.send_json(
                {"type": WsMessageType.PONG.value, "request_id": new_request_id()}
            )
            if inspect.isawaitable(pong):
                await pong
            return
        if frame_type in (WsMessageType.PEERS, WsMessageType.PEERS_UPDATE):
            devices = frame.get("devices")
            self._peers = list(devices) if isinstance(devices, list) else []
            self._peers_received_at = utc_now()
            return
        if frame_type == WsMessageType.PROGRESS:
            if self._on_progress is not None:
                await self._on_progress(
                    str(frame.get("task_id")),
                    str(frame.get("phase")),
                    int(frame.get("elapsed_ms") or 0),  # type: ignore[call-overload]
                )
            return
        if frame_type == WsMessageType.RESULT:
            message = ResultMessage.model_validate(frame)
            if not await self._waiter.deliver(message):
                logger.warning("收到未登记任务的结果，已忽略", task_id=message.task_id)
            return
        if frame_type == WsMessageType.ERROR:
            await self._on_error_frame(frame)

    async def _on_error_frame(self, frame: dict[str, object]) -> None:
        """`error` 帧：能对上任务就**立刻**收敛为失败，并带回那个码（D-1）。

        以前这里只记一行 warning，于是「center 在入口就拒了、根本没下发」在本地被当成
        「已下发但没回结果」，等到超时就落成 `timeout_unknown`。这抹掉了
        `01` §五 的核心不变式——「明确拒绝」和「不知道执没执行」是两件完全不同的事，
        后者要求人工去现场确认，前者只要求改参数重发。

        对齐靠 `request_id`：`ErrorObject` 的字段里**没有** `task_id`（`03` §1.2 冻结的
        7 个字段），而 `task_id` 是本地入口造的。唯一双方都有的键就是 `request_id`
        （ERR-002：入口生成、全链路一致），所以用它在等待者里反查。
        """
        raw = frame.get("error")
        if not isinstance(raw, dict):
            logger.warning("控制端收到无 error 体的错误帧", frame=frame)
            return
        try:
            error = ErrorObject.model_validate(raw)
        except Exception:  # noqa: BLE001 - 对端错误对象不合规时不该拖垮读循环
            logger.warning("控制端收到不合规的错误对象", raw=raw)
            return

        task_id = self._waiter.task_id_for_request(error.request_id)
        if task_id is None:
            # 与在途任务无关的错误帧（例如注册后某条控制帧被拒）：记下来，不改任何任务。
            logger.warning("控制端收到错误帧（无对应在途任务）", code=str(error.code))
            return
        if await self._waiter.fail(task_id, error):
            logger.info(
                "center 明确拒绝任务，本地按该码收敛",
                task_id=task_id,
                code=str(error.code),
                retryable=error.retryable,
            )
        else:
            logger.warning("错误帧命中的任务已收尾，忽略", task_id=task_id, code=str(error.code))

    # ---------------------------------------------------------------- 断开

    def attach(self, socket: FrameSocket) -> None:
        """换一条底层连接（重连成功后由连接守护调用）。

        只换 socket 与 `closed` 标志，**不碰** `TaskWaiter`：在途任务属于「这次任务」，
        不属于「这条连接」——断开时它们已被收敛成 `timeout_unknown`，重连后迟到的
        `result` 还要靠同一个等待者把结论修正回去（D-2）。顺带换掉等待者等于把
        D-2 的修正路径一起扔掉。
        """
        self._socket = socket
        self._closed = False

    def mark_closed(self) -> None:
        """把连接标成已关闭（读循环退出时自动调用，也可由调用方显式置位）。

        置位之后 `send_task()` 一律按 TASK-001 返回 `E_TASK_NOT_STARTED`，不再往外写帧。
        """
        self._closed = True

    async def mark_disconnected(self) -> list[str]:
        """连接断开：把所有在途任务收敛成 `timeout_unknown`（`05` §五「下发后断线」）。

        只覆盖**已下发**的任务——还没发出去的任务由发送路径回可重试错误（TASK-001），
        不走这里。返回受影响的任务列表。
        """
        self._closed = True
        return await self._waiter.abandon_all()


def new_task_message(
    *,
    conn_id: str,
    action: str,
    params: dict[str, object],
    heartbeat_interval_ms: int,
    deadline_ms: int,
    stale_ttl_ms: int,
) -> TaskMessage:
    """造一条 `task` 帧。`task_id` 与 `request_id` 都在入口生成（ERR-002）。"""
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=conn_id,
        action=action,
        params=params,
        heartbeat_interval_ms=heartbeat_interval_ms,
        deadline_ms=deadline_ms,
        stale_ttl_ms=stale_ttl_ms,
    )


def not_started_error(request_id: str) -> ErrorObject:
    """发送前就失败：`E_TASK_NOT_STARTED`，`retryable=true`（`05` §五 分界表首行）。

    与 `waiter.local_timeout_error()` 的 `E_TASK_UNKNOWN` 是**两个不同的结论**：
    这里是「确实没发出去，等价于没发过」，那里是「发出去了但不知道结果」。
    """
    return ErrorObject(
        code=ErrorCode.E_TASK_NOT_STARTED,
        message="任务未下发：连接已断开",
        retryable=True,
        source=ErrorSource.LOCAL_CLIENT,
        request_id=request_id,
        hint="重新连接后再发起任务",
    )


def _local_error(text: str) -> ErrorObject:
    """本地产生的错误对象。`request_id` 由调用点新造的情况仅限「连入口都没走到」。"""
    return ErrorObject(
        code=ErrorCode.E_INTERNAL,
        message=text,
        retryable=False,
        source=ErrorSource.LOCAL_CLIENT,
        request_id=new_request_id(),
    )


def _error_from_frame(frame: dict[str, object], fallback: str) -> ErrorObject:
    raw = frame.get("error")
    if isinstance(raw, dict):
        try:
            return ErrorObject.model_validate(raw)
        except Exception:  # noqa: BLE001 - 对端错误对象不一定合规，降级为本地错误
            logger.warning("对端 error 帧不合规，改用本地错误")
    return _local_error(fallback)


__all__ = [
    "not_started_error",
    "DEFAULT_HEARTBEAT_MS",
    "ClientConnectionError",
    "ClientWs",
    "ClosableFrameSocket",
    "FrameSocket",
    "JsonTransport",
    "WebsocketsAdapter",
    "new_task_message",
]
