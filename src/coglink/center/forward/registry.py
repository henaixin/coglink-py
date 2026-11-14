"""在线连接登记表与会话/待建连接表（R1 基础 + R2 扩展）。

R1 只有「`entity_id` → 当前挂着的一组 WebSocket」，用于 `reset` / 配额淘汰主动断开在线连接。
R2 按 `specs/R2-P2.md` §0 扩成「`entity_id` → 连接」+「`conn_id` → 归属与对端」：
新增 `sessions`（已建立的会话）与 `pending`（等待 edge 回 `connect_response` 的半开连接）。
**仍然只是进程内表**，不落库、不跨进程；center 重启后在飞任务由 watchdog 统一转 unknown。

绝大多数读写发生在事件循环线程（`WsSession.run` 与 Admin 端点），但 enroll 的配额淘汰要在
**写事务内**取在线快照（`05` §3.1.2(2)：在线的一律不参与淘汰），而写事务跑在 `SingleWriter`
的写线程上。因此这里用一把 `threading.Lock` 护住字典：临界区只有几次 `dict`/`set` 操作，
不含 `await`，不会阻塞事件循环。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from threading import Lock

from fastapi import WebSocket

from coglink.common.log import get_logger
from coglink.protocol.ws import WsRole

__all__ = [
    "CLOSE_POLICY_VIOLATION",
    "EVICTED_REASON",
    "IDENTITY_RESET_REASON",
    "ConnectionRegistry",
    "PendingConnect",
    "SESSION_LOST",
    "SESSION_READY",
    "Session",
]

logger = get_logger(__name__)

#: 标准 close code 1008：策略性断开（身份已作废 / 已被移出活跃集）。
CLOSE_POLICY_VIOLATION = 1008

#: 两种断开原因。取 `05` §3.1.2 的原文用词，设备侧可按它区分「该重新申领」与「该联系供方」。
IDENTITY_RESET_REASON = "identity_reset"
EVICTED_REASON = "evicted"

#: `03` §2.3 / `11` §7.2 的会话状态。`lost` 表示对端断开、客户端正在自动重连。
SESSION_READY = "ready"
SESSION_LOST = "lost"


@dataclass(slots=True)
class Session:
    """一条已建立的会话：`conn_id` 唯一，归属 `owner`（client），对端 `device_id`（edge）。"""

    conn_id: str
    owner: str
    device_id: str
    client_ws: WebSocket
    edge_ws: WebSocket
    created_at: datetime
    state: str = SESSION_READY


@dataclass(slots=True)
class PendingConnect:
    """`connect_request` 已转发、还没等到 `connect_response` 的半开连接。"""

    conn_id: str
    owner: str
    device_id: str
    client_ws: WebSocket
    request_id: str
    created_at: datetime


class ConnectionRegistry:
    """`entity_id → 当前挂着的一组 WebSocket`；断开是尽力而为，关不掉的那条会自己掉线。"""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._roles: dict[WebSocket, WsRole] = {}
        self._sessions: dict[str, Session] = {}
        self._pending: dict[str, PendingConnect] = {}
        self._lock = Lock()

    # ------------------------------------------------------------ R1 既有接口

    def add(self, entity_id: str, socket: WebSocket, *, role: WsRole | None = None) -> None:
        with self._lock:
            self._connections.setdefault(entity_id, set()).add(socket)
            if role is not None:
                self._roles[socket] = role

    def remove(self, entity_id: str, socket: WebSocket) -> None:
        with self._lock:
            sockets = self._connections.get(entity_id)
            if sockets is None:
                return
            sockets.discard(socket)
            if not sockets:
                del self._connections[entity_id]
            self._roles.pop(socket, None)

    def online(self) -> frozenset[str]:
        """当前在线的 `entity_id` 快照（配额淘汰与清理都要排除它们）。"""
        with self._lock:
            return frozenset(self._connections)

    def is_online(self, entity_id: str) -> bool:
        with self._lock:
            return entity_id in self._connections

    async def disconnect(self, entity_id: str, *, reason: str) -> bool:
        """断开该身份的**所有**连接，返回是否真的断开过。"""
        # 先取快照再把连接从表里摘掉，然后才 `await`：锁不能跨 `await` 持有。
        with self._lock:
            sockets = tuple(self._connections.pop(entity_id, ()))
            for socket in sockets:
                self._roles.pop(socket, None)
        if not sockets:
            return False
        for socket in sockets:
            try:
                await socket.close(code=CLOSE_POLICY_VIOLATION, reason=reason)
            except Exception:  # noqa: BLE001 - 连接可能已经被对端关掉，这里只记录，不阻断调用方
                logger.exception(
                    "关闭 WS 失败（连接可能已断开）",
                    entity_id=entity_id,
                    reason=reason,
                )
        return True

    # ------------------------------------------------------------ R2 新增接口

    def role_of(self, socket: WebSocket) -> WsRole | None:
        with self._lock:
            return self._roles.get(socket)

    def all_of_role(self, role: WsRole) -> tuple[WebSocket, ...]:
        """该角色的全部在线连接（下发 `peers_update` 用）。"""
        with self._lock:
            return tuple(
                socket
                for sockets in self._connections.values()
                for socket in sockets
                if self._roles.get(socket) is role
            )

    def one_of_entity(self, entity_id: str, *, role: WsRole) -> WebSocket | None:
        """取某身份在该角色下的一条连接（转发 `connect_request` / `task` 用）。"""
        with self._lock:
            for socket in self._connections.get(entity_id, ()):
                if self._roles.get(socket) is role:
                    return socket
        return None

    def has_role_connection(self, entity_id: str, *, role: WsRole) -> bool:
        return self.one_of_entity(entity_id, role=role) is not None

    # ------------------------------------------------------------ 待建连接表

    def put_pending(self, pending: PendingConnect) -> None:
        with self._lock:
            self._pending[pending.conn_id] = pending

    def take_pending(self, conn_id: str) -> PendingConnect | None:
        with self._lock:
            return self._pending.pop(conn_id, None)

    def pending_for_device(self, device_id: str) -> tuple[PendingConnect, ...]:
        with self._lock:
            return tuple(item for item in self._pending.values() if item.device_id == device_id)

    def drop_pending_for_client(self, socket: WebSocket) -> None:
        with self._lock:
            stale = [key for key, item in self._pending.items() if item.client_ws is socket]
            for key in stale:
                del self._pending[key]

    # ------------------------------------------------------------ 会话表

    def add_session(self, session: Session) -> None:
        with self._lock:
            self._sessions[session.conn_id] = session

    def session_for(self, conn_id: str) -> Session | None:
        with self._lock:
            return self._sessions.get(conn_id)

    def drop_session(self, conn_id: str) -> Session | None:
        with self._lock:
            return self._sessions.pop(conn_id, None)

    def mark_lost(self, socket: WebSocket) -> tuple[Session, ...]:
        with self._lock:
            affected = tuple(
                session
                for session in self._sessions.values()
                if session.edge_ws is socket or session.client_ws is socket
            )
            for session in affected:
                session.state = SESSION_LOST
            return affected

    def sessions_for_owner(self, owner: str) -> tuple[Session, ...]:
        with self._lock:
            return tuple(s for s in self._sessions.values() if s.owner == owner)

    def all_sessions(self) -> tuple[Session, ...]:
        with self._lock:
            return tuple(self._sessions.values())

    async def close_session(self, conn_id: str) -> Session | None:
        """按 `conn_id` 断开一条会话（Admin 的「断开会话」，`04` §6/§7.4）。

        先摘表再 `await`，锁不跨 await；两端都发正常关闭（1000），
        连接表由各 WS 循环的 finally 自行清理。
        """
        with self._lock:
            session = self._sessions.pop(conn_id, None)
        if session is None:
            return None
        sockets = (session.client_ws, session.edge_ws)
        seen: set[int] = set()
        for socket in sockets:
            if id(socket) in seen:
                continue
            seen.add(id(socket))
            try:
                await socket.close(code=1000, reason="session_closed")
            except Exception:  # noqa: BLE001 - 对端可能已断开，断开操作本身仍算成功
                logger.exception("关闭会话 WS 失败", conn_id=conn_id)
        return session
