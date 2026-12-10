"""edge-agent 的 WS 客户端：注册、收 `task`、回 `progress` / `result`（P2-05，§5 第 8 条）。

这一层只做搬运，不做决策：

- 收 `task` → 原样交给 `Runner.handle()`，把返回的结果帧发回去。
- 收 `connect_request` → 交给注册时的会话处理回调（P2-02 的 center 侧负责配对，
  edge 只需回 `connect_response`）。本轮只做「收到就回 ok」的最小往返，鉴权在 P5。
- 收 `ping` → 回 `pong`（`05` §3.5）。
- 运行期间由 runner 的心跳任务调 `send_progress()` 主动上报。

**不做的事**：不重连、不补传（`outbox` 属 P5-03）、不做命令执行（P5-01）、
不判断这个任务该不该执行——那是 center 的职责，edge 只执行收到的。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Final, Protocol

from pydantic import BaseModel, SecretStr

from coglink.common.ids import new_request_id
from coglink.common.log import get_logger
from coglink.common.time import utc_now_rfc3339
from coglink.edge.runner import Runner
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import (
    PROTOCOL_VERSION,
    ConnectResponseMessage,
    PongMessage,
    ProgressMessage,
    RegisterMessage,
    ResultMessage,
    TaskMessage,
    WsMessageType,
    WsRole,
)

logger = get_logger(__name__)

#: `05` §3.5：服务端给的心跳间隔兜底。
DEFAULT_HEARTBEAT_MS: Final = 30000


class FrameSocket(Protocol):
    """收发 JSON 帧的最小接口；同步（测试会话）与异步（生产）都接受。

    返回类型写成 `object` 是**故意的**：`WebSocketTestSession` 的方法直接返回结果，
    `websockets` 的方法返回协程。两种都要能塞进来，所以由 `_send` / `_recv` 用
    `inspect.isawaitable` 统一处理，而不是在协议里假定一种形态——假定一种的结果就是
    生产代码和测试代码要用两套 socket 包装。
    """

    def send_json(self, payload: object) -> object: ...

    def receive_json(self) -> object: ...


class EdgeConnectionError(Exception):
    """注册失败。携带统一错误对象，便于上层记录后退出。"""

    def __init__(self, error: ErrorObject) -> None:
        super().__init__(error.message)
        self.error = error


class EdgeWs:
    """一条 edge 连接。`socket` 与 `runner` 都由调用方注入。"""

    def __init__(
        self,
        *,
        socket: FrameSocket,
        runner: Runner,
        on_connect_request: Callable[[dict[str, object]], Awaitable[None]] | None = None,
    ) -> None:
        self._socket = socket
        self._runner = runner
        self._on_connect_request = on_connect_request
        self._heartbeat_ms = DEFAULT_HEARTBEAT_MS
        self._closed = False

    # ---------------------------------------------------------------- 只读

    @property
    def heartbeat_interval_ms(self) -> int:
        return self._heartbeat_ms

    @property
    def closed(self) -> bool:
        return self._closed

    # ---------------------------------------------------------------- 收发底座

    async def _send(self, message: BaseModel) -> None:
        """发一帧。`SecretStr` 按真值发出——掩码是给日志用的（P2-04 同口径）。"""
        payload = message.model_dump(mode="json", exclude_none=True)
        for name, value in message:
            if isinstance(value, SecretStr):
                payload[name] = value.get_secret_value()
        result = self._socket.send_json(payload)
        if inspect.isawaitable(result):
            await result

    async def _recv(self) -> dict[str, object]:
        """读一帧。

        同步 socket 直接调用、不包 `to_thread`：`WebSocketTestSession` 自带转发线程，
        再包一层只是把调用搬到第三个线程，测试里依赖主线程的超时保护会失效。
        """
        if inspect.iscoroutinefunction(self._socket.receive_json):
            raw = await self._socket.receive_json()
        else:
            raw = self._socket.receive_json()
        if not isinstance(raw, Mapping):
            raise EdgeConnectionError(_local_error("对端发送的不是 JSON 对象"))
        return dict(raw)

    # ---------------------------------------------------------------- 注册

    async def register(
        self,
        *,
        entity_id: str,
        secret: str,
        capabilities: list[str],
        client_version: str,
    ) -> dict[str, object]:
        """发 `register(role=edge)` 并等 `registered(ok=true)`。

        `capabilities` 是字符串数组（`05` §3.2）；`os` / `arch` 按 §5 第 2 条以
        `os=linux` 这种 `k=v` 形式塞进同一个数组，中心端投影进 `capabilities_json`。
        """
        await self._send(
            RegisterMessage(
                request_id=new_request_id(),
                role=WsRole.EDGE,
                entity_id=entity_id,
                secret=SecretStr(secret),
                protocol=PROTOCOL_VERSION,
                capabilities=capabilities,
                client_version=client_version,
            )
        )
        frame = await self._recv()
        if frame.get("type") == WsMessageType.ERROR:
            raise EdgeConnectionError(_error_from_frame(frame, "注册被拒绝"))
        if frame.get("type") != WsMessageType.REGISTERED:
            raise EdgeConnectionError(_local_error("注册未被确认：收到意外的帧类型"))
        if frame.get("ok") is not True:
            raise EdgeConnectionError(_error_from_frame(frame, "注册被拒绝"))
        heartbeat = frame.get("heartbeat_interval_ms")
        if isinstance(heartbeat, int) and heartbeat > 0:
            self._heartbeat_ms = heartbeat
        return frame

    # ---------------------------------------------------------------- 进度出口

    async def send_progress(self, message: ProgressMessage) -> None:
        """runner 的心跳任务通过这里上报。断连时**不抛**：执行不该被「报不上去」打断。"""
        try:
            await self._send(message)
        except Exception:  # noqa: BLE001 - 上报失败只记日志，任务照跑
            logger.warning("进度上报失败（连接可能已断）", task_id=message.task_id)

    async def send_result(self, message: ResultMessage) -> None:
        await self._send(message)

    # ---------------------------------------------------------------- 收循环

    async def receive_loop(self) -> None:
        """一直读到对端关闭。"""
        try:
            while True:
                await self.on_frame(await self._recv())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 断开是常态
            logger.warning("edge WS 读循环结束（连接已关闭）")
        finally:
            self._closed = True

    async def on_frame(self, frame: dict[str, object]) -> None:
        """处理一帧。公开方法：单测直接喂帧，不必起真实连接。"""
        frame_type = frame.get("type")
        if frame_type == WsMessageType.PING:
            await self.send_pong()
            return
        if frame_type == WsMessageType.CONNECT_REQUEST:
            if self._on_connect_request is not None:
                await self._on_connect_request(frame)
            return
        if frame_type == WsMessageType.TASK:
            task = TaskMessage.model_validate(frame)
            await self._send(await self._runner.handle(task))
            return
        if frame_type == WsMessageType.CONTROL:
            # 取消只记录：进程组终止属 P5-02，本轮 runner 不持有子进程。
            logger.info("收到控制帧", op=frame.get("op"), task_id=frame.get("task_id"))
            return
        if frame_type == WsMessageType.ERROR:
            error = _error_from_frame(frame, "运行期错误")
            logger.warning("edge 收到错误帧", code=error.code.value)

    # ---------------------------------------------------------------- 应答

    async def send_pong(self) -> None:
        """`05` §3.5：收到 `ping` 回 `pong`。"""
        await self._send(PongMessage(request_id=new_request_id(), ts=utc_now_rfc3339()))

    async def respond_connect(
        self,
        *,
        conn_id: str,
        request_id: str,
        ok: bool,
        error: ErrorObject | None = None,
    ) -> None:
        """回 `connect_response`。`05` §4.1：`conn_id` 原样带回，不新造。"""
        await self._send(
            ConnectResponseMessage(request_id=request_id, conn_id=conn_id, ok=ok, error=error)
        )

    def set_connect_handler(
        self, handler: Callable[[dict[str, object]], Awaitable[None]] | None
    ) -> None:
        """后置注入 `connect_request` 回调。

        存在理由是一个**真实的构造环**：回调要用 `self` 发 `connect_response`，
        而 `EdgeWs` 的构造需要 `runner`、`runner` 又需要 `ws.send_progress` 作进度出口。
        回调只在收到帧时才被调用（不是构造期），所以晚一步注入是安全的；
        给它一个公开方法，是为了不让入口模块去碰 `_on_connect_request` 私有字段——
        那会把「构造环」变成「实现细节泄漏」。
        """
        self._on_connect_request = handler


def _local_error(text: str) -> ErrorObject:
    return ErrorObject(
        code=ErrorCode.E_INTERNAL,
        message=text,
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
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


__all__ = ["DEFAULT_HEARTBEAT_MS", "EdgeConnectionError", "EdgeWs", "FrameSocket"]
