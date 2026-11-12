"""两个 WS 端点的注册、心跳、错误帧与业务分派（`05` §一~§三；P1-04 + R2）。

`register` / `ping` 的处理链路保持 R1 原样；其余入站帧统一交给 `ForwardHub.dispatch`
分派（`05` §一.5 的「不能静默忽略」仍然成立：分派不了就回 `error` 帧）。
注册成功后中心端按角色下发 `peers` / `peers_update`，连接结束时回调 `on_offline`。

拒绝口径：WS 的凭据在首帧 `register` 里，握手阶段没有可判的东西，因此「401」表达为
`registered(ok=false, error.code=E_AUTH_UNAUTHORIZED)` + `close(1008)`，与 `05` §3.2 的
失败样例一致（`IMPLEMENTATION-NOTES.md` §八.1 记了这层换算）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Final, cast

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError

from coglink.center.forward.auth import Authenticator, Principal
from coglink.center.forward.hub import ForwardHub
from coglink.center.forward.registry import ConnectionRegistry
from coglink.center.http import params_error
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_request_id
from coglink.common.log import bind_context, get_logger
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.errors import ErrorCode, ErrorSource
from coglink.protocol.routes import WS_CLIENT_PATH, WS_EDGE_PATH
from coglink.protocol.ws import (
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    ErrorMessage,
    PongMessage,
    RegisteredMessage,
    RegisterMessage,
    WsMessageType,
    WsRole,
)

logger = get_logger(__name__)

#: `05` §3.2 的成功样例：`heartbeat_interval_ms` 为 30000，与 `11` §2.1 的控制端默认值一致。
#: center 配置里没有对应字段（`11` §2.2 未定义），因此不新增配置项，只固定这一个常量。
HEARTBEAT_INTERVAL_MS: Final = 30_000

#: 标准 close code：1003 不支持的帧类型、1008 策略违规、1009 帧过大。
CLOSE_UNSUPPORTED_DATA: Final = 1003
CLOSE_POLICY_VIOLATION: Final = 1008
CLOSE_TOO_LARGE: Final = 1009


class _FrameError(Exception):
    """帧本身不合法。

    `close_code=None` 表示「还能继续用这条连接」：坏 JSON、非对象这类错误不会让双方
    失去帧边界，回一条错误帧即可（`05` §一.5 的「关闭对应流程」不等于掐断 socket）。
    过大、二进制帧、已注册后重复注册才会关连接。
    """

    def __init__(self, code: ErrorCode, message: str, *, close_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.close_code = close_code


def _request_id_of(payload: Mapping[str, object]) -> str | None:
    """取帧里的 `request_id` 并原样回写；缺失或非字符串返回 None（`05` §一.4 要求必填）。"""
    value = payload.get("request_id")
    if isinstance(value, str) and value:
        return value
    return None


class WsSession:
    """一条连接上的最小状态机：`connected → registered → closed`。

    `registry` 让 `reset` / 配额淘汰能主动断开正在连着的这条连接（`05` §3.1.2 第 2 步）：
    注册成功后登记，连接结束后注销，无论正常退出还是异常退出都注销。
    """

    def __init__(
        self,
        websocket: WebSocket,
        *,
        endpoint_role: WsRole,
        authenticator: Authenticator,
        registry: ConnectionRegistry,
        hub: ForwardHub,
    ) -> None:
        self._websocket = websocket
        self._endpoint_role = endpoint_role
        self._authenticator = authenticator
        self._registry = registry
        self._hub = hub

    async def run(self) -> None:
        await self._websocket.accept()
        entity_id: str | None = None
        principal: Principal | None = None
        try:
            principal = await self._register()
            if principal is None:
                return
            entity_id = principal.entity_id
            # `role` 一并登记：`peers_update` 广播与 `connect_request` 转发都按角色找连接。
            self._registry.add(entity_id, self._websocket, role=principal.role)
            # 会话期间的每一条日志都带 `device_id` / `entity_id`：`08` §八 要按它把
            # 「哪台设备的哪次重连」串起来，事后补是补不出来的。
            with bind_context(device_id=entity_id, role=str(principal.role)):
                await self._hub.on_online(principal, self._websocket)
                await self._serve(principal)
        except WebSocketDisconnect:
            return
        finally:
            # 先把连接从表里摘掉，再回调 on_offline：这样 `_device_rows()` 算出来的
            # `online` 已经是掉线后的值，`peers_update` 不会把刚断开的设备报成在线。
            if entity_id is not None:
                self._registry.remove(entity_id, self._websocket)
            if principal is not None and entity_id is not None:
                await self._hub.on_offline(principal, self._websocket)

    # ---------------------------------------------------------------- 注册

    async def _register(self) -> Principal | None:
        try:
            payload = await self._receive_object()
        except _FrameError as exc:
            await self._send_error(exc.code, new_request_id(), str(exc))
            await self._close(exc.close_code or CLOSE_POLICY_VIOLATION)
            return None

        request_id = _request_id_of(payload)
        if request_id is None:
            # 帧里没有可回写的 ID：只能给错误对象编一个（`03` §1.2 的 request_id 必填）。
            await self._reject_registration(
                new_request_id(),
                CogLinkError(
                    ErrorCode.E_INVALID_PARAMS,
                    "缺少 request_id",
                    details={"field": "request_id"},
                ),
            )
            return None

        if payload.get("type") != WsMessageType.REGISTER:
            await self._send_error(
                ErrorCode.E_INVALID_PARAMS, request_id, "连接后的第一帧必须是 register"
            )
            await self._close(CLOSE_POLICY_VIOLATION)
            return None

        try:
            message = RegisterMessage.model_validate(payload)
        except ValidationError as exc:
            await self._reject_registration(request_id, params_error(exc, fallback="<frame>"))
            return None

        try:
            principal = await self._authenticator.authenticate(
                message, endpoint_role=self._endpoint_role
            )
        except CogLinkError as exc:
            await self._reject_registration(message.request_id, exc, entity_id=message.entity_id)
            return None

        await self._send(
            RegisteredMessage(
                request_id=message.request_id,
                ok=True,
                protocol=PROTOCOL_VERSION,
                server_time=utc_now_rfc3339(),
                heartbeat_interval_ms=HEARTBEAT_INTERVAL_MS,
            )
        )
        logger.info(
            "WS 注册成功",
            request_id=message.request_id,
            entity_id=principal.entity_id,
            client_version=message.client_version,
        )
        return principal

    async def _reject_registration(
        self, request_id: str, error: CogLinkError, *, entity_id: str | None = None
    ) -> None:
        logger.warning(
            "WS 注册被拒",
            request_id=request_id,
            code=str(error.code),
            role=str(self._endpoint_role),
            entity_id=entity_id,
        )
        await self._send(
            RegisteredMessage(
                request_id=request_id,
                ok=False,
                protocol=PROTOCOL_VERSION,
                server_time=utc_now_rfc3339(),
                error=error.to_object(source=ErrorSource.CENTER, request_id=request_id),
            )
        )
        await self._close(CLOSE_POLICY_VIOLATION)

    # ---------------------------------------------------------------- 已注册

    async def _serve(self, principal: Principal) -> None:
        while True:
            try:
                payload = await self._receive_object()
            except _FrameError as exc:
                await self._send_error(exc.code, new_request_id(), str(exc))
                if exc.close_code is None:
                    continue
                await self._close(exc.close_code)
                return

            request_id = _request_id_of(payload)
            if request_id is None:
                await self._send_error(
                    ErrorCode.E_INVALID_PARAMS,
                    new_request_id(),
                    "缺少 request_id",
                    details={"field": "request_id"},
                )
                continue

            message_type = payload.get("type")

            if message_type == WsMessageType.PING:
                ts = payload.get("ts")
                if not isinstance(ts, str) or not ts:
                    await self._send_error(ErrorCode.E_INVALID_PARAMS, request_id, "ping 缺少 ts")
                    continue
                # 心跳同时是一次「我还活着」的落库：`11` §3.2 要求 `last_seen_at` 由注册与心跳
                # 共同刷新。先落库再回 pong——收到 pong 就意味着这一跳已经记进库里了。
                await self._authenticator.touch(principal.principal_id)
                await self._send(PongMessage(request_id=request_id, ts=ts))
                continue

            if message_type == WsMessageType.REGISTER:
                await self._send_error(
                    ErrorCode.E_INVALID_PARAMS, request_id, "本连接已注册，不能重复注册"
                )
                await self._close(CLOSE_POLICY_VIOLATION)
                return

            # 业务帧统一交给 hub：它按「角色 + type」决定转发/落库/回执，或抛出
            # CogLinkError 让我们回 `error` 帧。分派逻辑不放在 WsSession 里，帧边界
            # 与业务状态机才不会缠在一起（P2-02 也只改 hub，不动这条链路）。
            try:
                await self._hub.dispatch(self._websocket, principal, payload, request_id)
            except CogLinkError as exc:
                error = exc.to_object(source=ErrorSource.CENTER, request_id=request_id)
                await self._send(ErrorMessage(request_id=request_id, error=error))

    # ---------------------------------------------------------------- 收发

    async def _receive_object(self) -> dict[str, object]:
        message = await self._websocket.receive()
        data = cast(Mapping[str, object], message)

        if data.get("type") == "websocket.disconnect":
            code = data.get("code")
            raise WebSocketDisconnect(code if isinstance(code, int) else 1000)

        text = data.get("text")
        if not isinstance(text, str):
            raw = data.get("bytes")
            size = len(raw) if isinstance(raw, bytes) else 0
            if size > MAX_MESSAGE_BYTES:
                raise _FrameError(
                    ErrorCode.E_PAYLOAD_TOO_LARGE, "帧超过 1 MiB 上限", close_code=CLOSE_TOO_LARGE
                )
            raise _FrameError(
                ErrorCode.E_INVALID_PARAMS,
                "只接受 UTF-8 JSON 文本帧",
                close_code=CLOSE_UNSUPPORTED_DATA,
            )

        if len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise _FrameError(
                ErrorCode.E_PAYLOAD_TOO_LARGE, "帧超过 1 MiB 上限", close_code=CLOSE_TOO_LARGE
            )

        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _FrameError(ErrorCode.E_INVALID_PARAMS, f"帧不是合法 JSON：{exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise _FrameError(ErrorCode.E_INVALID_PARAMS, "帧必须是 JSON 对象")
        return cast(dict[str, object], parsed)

    async def _send(self, message: BaseModel) -> None:
        await self._websocket.send_json(message.model_dump(mode="json", exclude_none=True))

    async def _send_error(
        self,
        code: ErrorCode,
        request_id: str,
        message: str,
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        error = CogLinkError(code, message, details=details).to_object(
            source=ErrorSource.CENTER, request_id=request_id
        )
        await self._send(ErrorMessage(request_id=request_id, error=error))

    async def _close(self, code: int) -> None:
        await self._websocket.close(code=code)


def build_router(
    authenticator: Authenticator, registry: ConnectionRegistry, hub: ForwardHub
) -> APIRouter:
    """把两个端点挂到一个 router 上。路径常量取自 `protocol.routes`，不在这里重写字符串。"""
    router = APIRouter()

    @router.websocket(WS_CLIENT_PATH)
    async def client_endpoint(websocket: WebSocket) -> None:
        await WsSession(
            websocket,
            endpoint_role=WsRole.CLIENT,
            authenticator=authenticator,
            registry=registry,
            hub=hub,
        ).run()

    @router.websocket(WS_EDGE_PATH)
    async def edge_endpoint(websocket: WebSocket) -> None:
        await WsSession(
            websocket,
            endpoint_role=WsRole.EDGE,
            authenticator=authenticator,
            registry=registry,
            hub=hub,
        ).run()

    return router
