"""center 转发面的会话/设备/任务协调器（R2）。

`WsSession` 只负责帧边界与注册，`05` §二 里除 `register`/`ping`/`pong`/`error` 之外的
消息类型全部由这里分派。所有状态（连接、`conn_id` 归属、待建连接）都在
`ConnectionRegistry` 的进程内表里，**不新增 WS 消息类型、不给任何帧加字段**。

P2-01 落 `peers` / `peers_update` / `connect_request` → `connect_response` 往返与
`conn_id` 归属；P2-02 把 `task` / `progress` / `result` / `control` 交给 `TaskManager`
（`center/forward/tasks.py`），这里只做「角色 + 类型」的分派。其余已知类型仍回
R1 的 `E_INVALID_PARAMS` 错误帧（不静默吞掉、也不提前改错误码）。
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from fastapi import WebSocket
from pydantic import BaseModel, ValidationError

from coglink.center.forward.auth import Principal
from coglink.center.forward.registry import (
    ConnectionRegistry,
    PendingConnect,
    Session,
)
from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_request_id
from coglink.common.log import get_logger
from coglink.common.time import utc_now
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import (
    ConnectRequestMessage,
    ConnectResponseMessage,
    PeersMessage,
    PeersUpdateMessage,
    WsMessageType,
    WsRole,
)

if TYPE_CHECKING:
    from coglink.center.forward.tasks import TaskManager

logger = get_logger(__name__)

#: `05` §4.1：会话空闲 30 分钟过期；任务进行中不得因空闲回收（本轮按会话创建时刻判）。
SESSION_IDLE_TIMEOUT: Final = timedelta(minutes=30)


def _center_error(code: ErrorCode, message: str, request_id: str) -> ErrorObject:
    """center 自己产生的失败：补上边界才知道的 `source` / `request_id`。"""
    return CogLinkError(code, message).to_object(source=ErrorSource.CENTER, request_id=request_id)


async def send_frame(socket: WebSocket, message: BaseModel) -> None:
    """所有中心端主动下发/转发的帧都走这里，保证 `exclude_none=True` 一种形状。"""
    await socket.send_json(message.model_dump(mode="json", exclude_none=True))


class ForwardHub:
    """持有 forward 库写者与进程内连接表，按角色分派业务帧。"""

    def __init__(
        self,
        writer: SingleWriter,
        registry: ConnectionRegistry,
        tasks: TaskManager,
    ) -> None:
        self._writer = writer
        self._registry = registry
        self._tasks = tasks

    # ---------------------------------------------------------------- 设备快照

    async def _device_rows(self) -> list[dict[str, object]]:
        """从 `principal` 构造设备快照（`05` §二 `peers` / `03` §2.3 `ljb_devices`）。

        `os` / `arch` / `agent_version` 按 §5 第 2 条投影自 `capabilities_json`，
        不新增列、不新增协议字段。`fetched_at` 由 local-client 本地计时，不进这一帧。
        """
        rows = await self._writer.fetch_all(
            "SELECT entity_id, device_code, name, capabilities_json, client_version,"
            " created_at, last_seen_at"
            " FROM principal WHERE role = 'edge' AND enabled = 1 AND purged_at IS NULL"
            " ORDER BY created_at"
        )
        devices: list[dict[str, object]] = []
        for row in rows:
            entity_id = str(row["entity_id"])
            raw_caps = json.loads(str(row["capabilities_json"] or "[]"))
            capabilities = (
                [str(item) for item in raw_caps if isinstance(item, str)]
                if isinstance(raw_caps, list)
                else []
            )
            projected: dict[str, str] = {}
            for item in capabilities:
                key, separator, value = item.partition("=")
                if separator:
                    projected[key] = value
            devices.append(
                {
                    "device_id": entity_id,
                    # 用户手里的设备码要能用来查询/连接，快照里必须带出来。
                    "device_code": row["device_code"],
                    "name": str(row["name"]) if row["name"] is not None else entity_id,
                    "online": self._registry.has_role_connection(entity_id, role=WsRole.EDGE),
                    "os": projected.get("os"),
                    "arch": projected.get("arch"),
                    "agent_version": projected.get("agent_version")
                    or (str(row["client_version"]) if row["client_version"] is not None else None),
                    "capabilities": capabilities,
                    "last_seen": row["last_seen_at"],
                    "registered_at": row["created_at"],
                }
            )
        return devices

    async def _broadcast_peers_update(self) -> None:
        devices = await self._device_rows()
        for socket in self._registry.all_of_role(WsRole.CLIENT):
            try:
                await send_frame(
                    socket,
                    PeersUpdateMessage(request_id=new_request_id(), devices=devices),
                )
            except Exception:  # noqa: BLE001 - 单条 client 断开不能阻断整体刷新
                logger.exception("下发 peers_update 失败（连接可能已断开）")

    # ---------------------------------------------------------------- 上下线

    async def on_online(self, principal: Principal, socket: WebSocket) -> None:
        if principal.role is WsRole.CLIENT:
            await send_frame(
                socket,
                PeersMessage(request_id=new_request_id(), devices=await self._device_rows()),
            )
        elif principal.role is WsRole.EDGE:
            await self._broadcast_peers_update()

    async def on_offline(self, principal: Principal, socket: WebSocket) -> None:
        """连接结束：edge 掉线要把半开会话判为对端断开、相关会话标 `lost`。"""
        if principal.role is WsRole.CLIENT:
            self._registry.drop_pending_for_client(socket)
            return

        for pending in self._registry.pending_for_device(principal.entity_id):
            self._registry.take_pending(pending.conn_id)
            await self._reject_connect(
                pending, ErrorCode.E_SESSION_PEER_GONE, "对端在会话建立过程中断开"
            )
        lost = self._registry.mark_lost(socket)
        if lost:
            logger.warning("会话对端断开，标记为 lost", count=len(lost))
        await self._broadcast_peers_update()

    # ---------------------------------------------------------------- 分派

    async def dispatch(
        self,
        socket: WebSocket,
        principal: Principal,
        payload: dict[str, object],
        request_id: str,
    ) -> None:
        message_type = payload.get("type")
        if message_type == WsMessageType.CONNECT_REQUEST and principal.role is WsRole.CLIENT:
            await self._on_connect_request(socket, principal, payload, request_id)
            return
        if message_type == WsMessageType.CONNECT_RESPONSE and principal.role is WsRole.EDGE:
            await self._on_connect_response(socket, payload, request_id)
            return
        # P2-02：四种任务帧按 `05` §二 的方向分派。方向写死在「角色 + 类型」上，反方向
        # 的帧落到下面的 `E_INVALID_PARAMS`，不会串到别的端。
        if message_type == WsMessageType.TASK and principal.role is WsRole.CLIENT:
            await self._tasks.on_task(principal, payload, request_id)
            return
        if message_type == WsMessageType.CONTROL and principal.role is WsRole.CLIENT:
            await self._tasks.on_control(principal, payload, request_id)
            return
        if message_type == WsMessageType.PROGRESS and principal.role is WsRole.EDGE:
            await self._tasks.on_progress(socket, payload, request_id)
            return
        if message_type == WsMessageType.RESULT and principal.role is WsRole.EDGE:
            await self._tasks.on_result(socket, payload, request_id)
            return
        # 已知但本轮不处理（或方向不对）的类型一律 `E_INVALID_PARAMS`，并把原 type 放
        # 进 details 供排障。`05` §一.5 要求「不能静默忽略」，这里没有静默分支。
        raise CogLinkError(
            ErrorCode.E_INVALID_PARAMS,
            f"当前不接受的消息类型：{message_type or '<missing>'}",
            details={"type": str(message_type or "")},
        )

    # ---------------------------------------------------------------- connect

    async def _on_connect_request(
        self,
        socket: WebSocket,
        principal: Principal,
        payload: dict[str, object],
        request_id: str,
    ) -> None:
        try:
            message = ConnectRequestMessage.model_validate(payload)
        except ValidationError as exc:
            field = ".".join(str(part) for part in exc.errors()[0].get("loc", ())) or "<frame>"
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                f"字段不合法：{field}",
                details={"field": field},
            ) from exc

        existing = self._registry.session_for(message.conn_id)
        if existing is not None:
            if existing.owner != principal.entity_id:
                code, text = ErrorCode.E_SESSION_FOREIGN, "该 conn_id 属于其他控制端"
            elif utc_now() - existing.created_at > SESSION_IDLE_TIMEOUT:
                code, text = ErrorCode.E_SESSION_EXPIRED, "会话已过期，请重新建立"
            else:
                code, text = ErrorCode.E_CONFLICT, "conn_id 已被占用"
            await send_frame(
                socket,
                ConnectResponseMessage(
                    request_id=request_id,
                    conn_id=message.conn_id,
                    ok=False,
                    error=_center_error(code, text, request_id),
                ),
            )
            return

        # 用户手里只有设备屏幕上显示的「设备码」（XXXX-XXXX-XXXX），
        # 而注册表按 `entity_id`（`dev-...`）索引。两者都要能连，
        # 否则用户永远连不上自己看得见的那台设备。
        row = await self._writer.fetch_one(
            "SELECT entity_id FROM principal WHERE role = 'edge'"
            " AND (entity_id = ? OR device_code = ?)"
            " AND enabled = 1 AND purged_at IS NULL",
            (message.device_id, message.device_id),
        )
        failure_code: ErrorCode | None = None
        text = ""
        edge_socket: WebSocket | None = None
        if row is None:
            failure_code, text = ErrorCode.E_DEVICE_NOT_FOUND, "设备不存在或未登记"
        else:
            resolved_id = str(row["entity_id"])
            edge_socket = self._registry.one_of_entity(resolved_id, role=WsRole.EDGE)
            if edge_socket is None:
                failure_code, text = ErrorCode.E_DEVICE_OFFLINE, "设备当前不在线"
        if failure_code is not None:
            await send_frame(
                socket,
                ConnectResponseMessage(
                    request_id=request_id,
                    conn_id=message.conn_id,
                    ok=False,
                    error=_center_error(failure_code, text, request_id),
                ),
            )
            return

        # `SecretStr.model_dump()` 会掩码，这里按协议原样转发明文给 edge 校验。
        self._registry.put_pending(
            PendingConnect(
                conn_id=message.conn_id,
                owner=principal.entity_id,
                # 存**解析后的** entity_id：后续任务下发要用它查 edge 连接，
                # 存设备码会让 `has_role_connection` 查不到 → 假掉线。
                device_id=resolved_id,
                client_ws=socket,
                request_id=request_id,
                created_at=utc_now(),
            )
        )
        assert edge_socket is not None  # noqa: S101 - 上面 code 分支已保证
        await edge_socket.send_json(
            {
                "type": WsMessageType.CONNECT_REQUEST,
                "request_id": request_id,
                "conn_id": message.conn_id,
                "device_id": resolved_id,
                "password": message.password.get_secret_value(),
                "purpose": message.purpose,
            }
        )

    async def _on_connect_response(
        self, socket: WebSocket, payload: dict[str, object], request_id: str
    ) -> None:
        try:
            message = ConnectResponseMessage.model_validate(payload)
        except ValidationError as exc:
            field = ".".join(str(part) for part in exc.errors()[0].get("loc", ())) or "<frame>"
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                f"字段不合法：{field}",
                details={"field": field},
            ) from exc

        pending = self._registry.take_pending(message.conn_id)
        if pending is None:
            raise CogLinkError(
                ErrorCode.E_INVALID_PARAMS,
                "没有等待中的 connect_request",
                details={"conn_id": message.conn_id},
            )

        if message.ok:
            self._registry.add_session(
                Session(
                    conn_id=pending.conn_id,
                    owner=pending.owner,
                    device_id=pending.device_id,
                    client_ws=pending.client_ws,
                    edge_ws=socket,
                    created_at=utc_now(),
                )
            )
        await send_frame(
            pending.client_ws,
            ConnectResponseMessage(
                request_id=pending.request_id,
                conn_id=pending.conn_id,
                ok=message.ok,
                error=message.error,
            ),
        )

    async def _reject_connect(self, pending: PendingConnect, code: ErrorCode, text: str) -> None:
        await send_frame(
            pending.client_ws,
            ConnectResponseMessage(
                request_id=pending.request_id,
                conn_id=pending.conn_id,
                ok=False,
                error=_center_error(code, text, pending.request_id),
            ),
        )
