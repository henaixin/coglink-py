"""节点下载记录、分发状态与 applied 上报（P3-04/P3-06；`04` §五、`11` §3.3）。

applied 不是客户端可以随便写的状态：本模块只接受「该节点最近一次成功下载的目标版本」。
下载路由是唯一写 `kb_sync_event(kind='download')` 的入口，因此这条校验把「上报的版本」
和「真实下载过的版本」绑在一起；没有下载记录或版本不符都拒绝并留痕。

P3-06 起，这里同时承担分发状态查询：
`kb_node_applied` 保存每个节点最近一次 applied 版本与同步时间，
`kb_sync_event` 保存下载/上报失败的审计记录；两者都是 `11` §3.3 的既有表。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import cast

from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339
from coglink.kb.version import version_key
from coglink.protocol.errors import ErrorCode

__all__ = ["NodeStatus", "NodeSyncService"]

_EVENT_KINDS = frozenset({"check", "download", "apply", "report", "submit"})


@dataclass(frozen=True, slots=True)
class NodeStatus:
    """`GET /api/v1/kb/nodes/{node_id}/status` 的服务层投影。"""

    node_id: str
    applied_version: str | None
    latest_version: str | None
    update_available: bool
    last_status: str | None
    last_check_at: str | None
    last_sync_at: str | None
    last_error_code: str | None
    last_error: dict[str, object] | None
    bytes_downloaded: int | None
    duration_ms: int | None

    def to_wire(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "applied_version": self.applied_version,
            "latest_version": self.latest_version,
            "update_available": self.update_available,
            "last_status": self.last_status,
            "last_check_at": self.last_check_at,
            "last_sync_at": self.last_sync_at,
            "last_error_code": self.last_error_code,
            "last_error": self.last_error,
            "bytes_downloaded": self.bytes_downloaded,
            "duration_ms": self.duration_ms,
        }


class NodeSyncService:
    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    async def record_download(
        self,
        *,
        node_id: str,
        request_id: str,
        from_version: str | None,
        to_version: str,
        bytes_downloaded: int,
        duration_ms: int,
        mode: str = "full",
    ) -> None:
        """记录一次成功的包下载；applied 校验以这条记录为准。

        下载成功但尚未 applied 时 `last_status='pending'`，让分发状态能看出
        「已下载、待切换」这一中间态；`applied_version` 不在此时改写。
        """
        if mode not in {"delta", "full"}:
            raise ValueError(f"mode 必须是 delta 或 full，实际 {mode!r}")
        now = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> None:
            self._ensure_node(conn, node_id, now)
            conn.execute(
                "INSERT INTO kb_sync_event(event_id, node_id, request_id, kind, from_version,"
                " to_version, mode, status, error_code, bytes, duration_ms, created_at)"
                " VALUES (?, ?, ?, 'download', ?, ?, ?, 'ok', NULL, ?, ?, ?)",
                (
                    new_ulid(),
                    node_id,
                    request_id,
                    from_version,
                    to_version,
                    mode,
                    bytes_downloaded,
                    duration_ms,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO kb_node_applied(node_id, applied_version, last_check_at,"
                " last_sync_at, last_status, last_error_code, bytes_downloaded,"
                " duration_ms, updated_at)"
                " VALUES (?, NULL, ?, NULL, 'pending', NULL, ?, ?, ?)"
                " ON CONFLICT(node_id) DO UPDATE SET"
                " last_check_at = excluded.last_check_at,"
                " last_status = 'pending',"
                " last_error_code = NULL,"
                " bytes_downloaded = excluded.bytes_downloaded,"
                " duration_ms = excluded.duration_ms,"
                " updated_at = excluded.updated_at",
                (node_id, now, bytes_downloaded, duration_ms, now),
            )

        await self._writer.transaction(work)

    async def record_failure(
        self,
        *,
        node_id: str,
        request_id: str,
        kind: str,
        from_version: str | None,
        to_version: str | None,
        mode: str | None,
        error_code: str,
        bytes_downloaded: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        """记录一次下载/应用/上报失败；不触碰最近一次成功的 applied 版本。"""
        if kind not in _EVENT_KINDS:
            raise ValueError(f"事件类型不合法：{kind}")
        if mode is not None and mode not in {"delta", "full"}:
            raise ValueError(f"mode 必须是 delta 或 full，实际 {mode!r}")
        now = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> None:
            self._ensure_node(conn, node_id, now)
            conn.execute(
                "INSERT INTO kb_sync_event(event_id, node_id, request_id, kind, from_version,"
                " to_version, mode, status, error_code, bytes, duration_ms, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'failed', ?, ?, ?, ?)",
                (
                    new_ulid(),
                    node_id,
                    request_id,
                    kind,
                    from_version,
                    to_version,
                    mode,
                    error_code,
                    bytes_downloaded,
                    duration_ms,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO kb_node_applied(node_id, applied_version, last_check_at,"
                " last_sync_at, last_status, last_error_code, bytes_downloaded,"
                " duration_ms, updated_at)"
                " VALUES (?, NULL, ?, NULL, 'failed', ?, ?, ?, ?)"
                " ON CONFLICT(node_id) DO UPDATE SET"
                " last_check_at = excluded.last_check_at,"
                " last_status = 'failed',"
                " last_error_code = excluded.last_error_code,"
                " bytes_downloaded = COALESCE(excluded.bytes_downloaded,"
                " kb_node_applied.bytes_downloaded),"
                " duration_ms = COALESCE(excluded.duration_ms, kb_node_applied.duration_ms),"
                " updated_at = excluded.updated_at",
                (node_id, now, error_code, bytes_downloaded, duration_ms, now),
            )

        await self._writer.transaction(work)

    async def report_applied(
        self,
        *,
        node_id: str,
        version: str,
        request_id: str = "",
    ) -> dict[str, object]:
        """校验「下载目标版本」后幂等更新 `kb_node_applied`；失败也留痕。"""
        try:
            return await self._report_applied(node_id=node_id, version=version)
        except CogLinkError as exc:
            # 校验事务已回滚；失败记录必须在新的写事务里落，否则会被一起回滚。
            await self.record_failure(
                node_id=node_id,
                request_id=request_id,
                kind="apply",
                from_version=None,
                to_version=version,
                mode=None,
                error_code=exc.code.value,
            )
            raise

    async def _report_applied(self, *, node_id: str, version: str) -> dict[str, object]:
        def work(conn: sqlite3.Connection) -> dict[str, object]:
            now = utc_now_rfc3339()
            self._ensure_node(conn, node_id, now)
            row = conn.execute(
                "SELECT to_version FROM kb_sync_event"
                " WHERE node_id = ? AND kind = 'download' AND status = 'ok'"
                " ORDER BY rowid DESC LIMIT 1",
                (node_id,),
            ).fetchone()
            if row is None:
                raise CogLinkError(
                    ErrorCode.E_CONFLICT,
                    "该节点没有下载记录，不能上报 applied",
                    hint="applied 只能由原子切换成功后的内部调用发出；先完成一次 sync_download",
                    details={"node_id": node_id, "reason": "no_download_record"},
                )
            target = cast(str, row["to_version"])
            if version != target:
                raise CogLinkError(
                    ErrorCode.E_CONFLICT,
                    "上报版本与最近一次下载的目标版本不一致",
                    hint="applied 必须等于本节点下载记录里的 to_version",
                    details={
                        "node_id": node_id,
                        "version": version,
                        "target_version": target,
                        "reason": "version_mismatch",
                    },
                )

            existing = conn.execute(
                "SELECT applied_version FROM kb_node_applied WHERE node_id = ?", (node_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO kb_node_applied(node_id, applied_version, last_check_at,"
                    " last_sync_at, last_status, last_error_code, bytes_downloaded,"
                    " duration_ms, updated_at)"
                    " VALUES (?, ?, ?, ?, 'ok', NULL, NULL, NULL, ?)",
                    (node_id, version, now, now, now),
                )
            else:
                conn.execute(
                    "UPDATE kb_node_applied SET applied_version = ?, last_check_at = ?,"
                    " last_sync_at = ?, last_status = 'ok', last_error_code = NULL,"
                    " updated_at = ? WHERE node_id = ?",
                    (version, now, now, now, node_id),
                )
            return {
                "node_id": node_id,
                "applied_version": version,
                "last_sync_at": now,
            }

        return cast(dict[str, object], await self._writer.transaction(work))

    async def status(self, node_id: str) -> NodeStatus:
        """只读分发状态；节点从未同步时返回空状态，不臆造行。"""

        def read(conn: sqlite3.Connection) -> NodeStatus:
            latest = conn.execute(
                "SELECT version FROM kb_release ORDER BY major DESC, minor DESC LIMIT 1"
            ).fetchone()
            latest_version = None if latest is None else cast(str, latest["version"])
            row = conn.execute(
                "SELECT applied_version, last_check_at, last_sync_at, last_status,"
                " last_error_code, bytes_downloaded, duration_ms, updated_at"
                " FROM kb_node_applied WHERE node_id = ?",
                (node_id,),
            ).fetchone()

            applied_version: str | None = None
            last_status: str | None = None
            last_check_at: str | None = None
            last_sync_at: str | None = None
            last_error_code: str | None = None
            bytes_downloaded: int | None = None
            duration_ms: int | None = None
            updated_at: str | None = None
            if row is not None:
                applied_version = cast(str | None, row["applied_version"])
                last_status = cast(str | None, row["last_status"])
                last_check_at = cast(str | None, row["last_check_at"])
                last_sync_at = cast(str | None, row["last_sync_at"])
                last_error_code = cast(str | None, row["last_error_code"])
                bytes_downloaded = cast(int | None, row["bytes_downloaded"])
                duration_ms = cast(int | None, row["duration_ms"])
                updated_at = cast(str, row["updated_at"])

            last_error: dict[str, object] | None = None
            if last_error_code is not None:
                event = conn.execute(
                    "SELECT kind, request_id, created_at FROM kb_sync_event"
                    " WHERE node_id = ? AND status = 'failed'"
                    " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (node_id,),
                ).fetchone()
                last_error = {
                    "code": last_error_code,
                    "at": (
                        cast(str, event["created_at"])
                        if event is not None
                        else (updated_at or last_check_at)
                    ),
                    "kind": None if event is None else cast(str, event["kind"]),
                    "request_id": None if event is None else cast(str, event["request_id"]),
                }

            update_available = latest_version is not None and (
                applied_version is None
                or version_key(latest_version) > version_key(applied_version)
            )
            return NodeStatus(
                node_id=node_id,
                applied_version=applied_version,
                latest_version=latest_version,
                update_available=update_available,
                last_status=last_status,
                last_check_at=last_check_at,
                last_sync_at=last_sync_at,
                last_error_code=last_error_code,
                last_error=last_error,
                bytes_downloaded=bytes_downloaded,
                duration_ms=duration_ms,
            )

        return cast(NodeStatus, await self._writer.transaction(read))

    @staticmethod
    def _ensure_node(conn: sqlite3.Connection, node_id: str, now: str) -> None:
        conn.execute(
            "INSERT INTO kb_node(node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)"
            " ON CONFLICT(node_id) DO NOTHING",
            (node_id, node_id, now),
        )
