"""在线连接登记表：`reset` / 配额淘汰要能主动断开「正在连着」的那条 WS。

R1 没有会话层（`conn_id` 属 R2），因此这里只记「哪个 `entity_id` 现在挂着几条连接」，
断开手段是 WS 关闭帧（code 1008 + `reason`）。`05` §3.1.2 写的 `conn_close(reason=...)`
是会话层消息，等 R2 有 `conn_id` 之后再落到那个帧上——口径记在 `IMPLEMENTATION-NOTES.md`。

绝大多数读写发生在事件循环线程（`WsSession.run` 与 Admin 端点），但 enroll 的配额淘汰要在
**写事务内**取在线快照（`05` §3.1.2(2)：在线的一律不参与淘汰），而写事务跑在 `SingleWriter`
的写线程上。因此这里用一把 `threading.Lock` 护住字典：临界区只有几次 `dict`/`set` 操作，
不含 `await`，不会阻塞事件循环。
"""

from __future__ import annotations

from threading import Lock

from fastapi import WebSocket

from coglink.common.log import get_logger

__all__ = [
    "CLOSE_POLICY_VIOLATION",
    "EVICTED_REASON",
    "IDENTITY_RESET_REASON",
    "ConnectionRegistry",
]

logger = get_logger(__name__)

#: 标准 close code 1008：策略性断开（身份已作废 / 已被移出活跃集）。
CLOSE_POLICY_VIOLATION = 1008

#: 两种断开原因。取 `05` §3.1.2 的原文用词，设备侧可按它区分「该重新申领」与「该联系供方」。
IDENTITY_RESET_REASON = "identity_reset"
EVICTED_REASON = "evicted"


class ConnectionRegistry:
    """`entity_id → 当前挂着的一组 WebSocket`。断开是尽力而为，关不掉的那条会自己掉线。"""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._lock = Lock()

    def add(self, entity_id: str, socket: WebSocket) -> None:
        with self._lock:
            self._connections.setdefault(entity_id, set()).add(socket)

    def remove(self, entity_id: str, socket: WebSocket) -> None:
        with self._lock:
            sockets = self._connections.get(entity_id)
            if sockets is None:
                return
            sockets.discard(socket)
            if not sockets:
                del self._connections[entity_id]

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
