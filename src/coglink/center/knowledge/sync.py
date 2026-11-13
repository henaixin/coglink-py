"""节点下载记录与 applied 上报（P3-04；`04` §五、`specs/R3-P3.md` §2 注 7）。

applied 不是客户端可以随便写的状态：本模块只接受「该节点最近一次成功下载的目标版本」。
下载路由是唯一写 `kb_sync_event(kind='download')` 的入口，因此这条校验把「上报的版本」
和「真实下载过的版本」绑在一起；没有下载记录或版本不符都拒绝。

`kb_node` 的正式创建/分发查询属 P3-06，这里只在首次下载/上报时补一行逻辑身份，
避免 `kb_node_applied.node_id` 的外键把端点卡死。
"""

from __future__ import annotations

import sqlite3
from typing import cast

from coglink.common.db import SingleWriter
from coglink.common.errors import CogLinkError
from coglink.common.ids import new_ulid
from coglink.common.time import utc_now_rfc3339
from coglink.protocol.errors import ErrorCode

__all__ = ["NodeSyncService"]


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
    ) -> None:
        """记录一次成功的 full bundle 下载；applied 校验以这条记录为准。"""
        now = utc_now_rfc3339()

        def work(conn: sqlite3.Connection) -> None:
            self._ensure_node(conn, node_id, now)
            conn.execute(
                "INSERT INTO kb_sync_event(event_id, node_id, request_id, kind, from_version,"
                " to_version, mode, status, error_code, bytes, duration_ms, created_at)"
                " VALUES (?, ?, ?, 'download', ?, ?, 'full', 'ok', NULL, ?, ?, ?)",
                (
                    new_ulid(),
                    node_id,
                    request_id,
                    from_version,
                    to_version,
                    bytes_downloaded,
                    duration_ms,
                    now,
                ),
            )

        await self._writer.transaction(work)

    async def report_applied(self, *, node_id: str, version: str) -> dict[str, object]:
        """校验「下载目标版本」后幂等更新 `kb_node_applied`。"""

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

    @staticmethod
    def _ensure_node(conn: sqlite3.Connection, node_id: str, now: str) -> None:
        conn.execute(
            "INSERT INTO kb_node(node_id, name, enabled, created_at) VALUES (?, ?, 1, ?)"
            " ON CONFLICT(node_id) DO NOTHING",
            (node_id, node_id, now),
        )
