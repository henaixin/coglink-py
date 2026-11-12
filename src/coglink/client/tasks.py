"""local-client 的任务落盘：`state/tasks.db` 的 `local_task`（`11` §3.4、`08` §3.1）。

这张表存在的唯一理由是 **发送前持久化**：`task` 帧发出去之前，任务必须先落盘。
否则「结果早于等待者登记」就会丢结果（TASK-004）——WS 回包到达与本地 `await` 登记
是两条独立的时间线，谁先谁后不由代码顺序决定，只有落盘能把顺序定下来。

**不存明文参数。** `params_redacted_json` 走 `common.redact.sanitize`，`params_md5` 是
规范 JSON 字节的 MD5（`11` §一：只用于完整性/去重，非签名）。SSH 密码、私钥、设备密码
只存在于当次调用内存，任何分支都不落盘（`11` §3.4 末段）。

**崩溃后的口径**（`11` §3.4 末段）：无法确认是否下发的任务按 `unknown` 处理，不猜。
`pending_after_crash()` 就是给启动路径用的：它只返回「还没终态」的行，由调用方决定
怎么呈现，本模块不做任何自动重试。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict

from coglink.common.db import Database, SingleWriter
from coglink.common.log import get_logger
from coglink.common.redact import sanitize
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now

logger = get_logger(__name__)

#: `11` §3.2 八个 status 里这五个是终态；与 center 侧 `tasks.py` 同口径。
TERMINAL_STATUSES: Final = frozenset(
    {"succeeded", "failed", "timeout_not_started", "timeout_unknown", "cancelled"}
)

_TERMINAL_SQL: Final = "('succeeded','failed','timeout_not_started','timeout_unknown','cancelled')"


def canonical_json(value: object) -> str:
    """规范 JSON：`params_md5` 的输入字节，排序 + 紧凑分隔符（`11` §一）。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def params_md5(params: dict[str, object]) -> str:
    """参数摘要。只用于完整性与去重比对，不是签名、不能反推参数。"""
    return hashlib.md5(canonical_json(params).encode("utf-8")).hexdigest()


class LocalTask(BaseModel):
    """`local_task` 的一行。`params` 只以脱敏形式存在。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    request_id: str
    status: str
    action: str
    params_redacted_json: str
    params_md5: str
    created_at: str
    updated_at: str


class LocalTaskStore:
    """`local_task` 的读写。所有写都走单写者，读也走同一条队列。"""

    def __init__(self, writer: SingleWriter) -> None:
        self._writer = writer

    # ---------------------------------------------------------------- 建库

    @staticmethod
    def database(state_dir: Path) -> Database:
        """`state/tasks.db`（`08` §3.1 的目录布局）。"""
        return Database(
            path=state_dir / "tasks.db",
            migrations_dir=Path(__file__).resolve().parents[3] / "migrations" / "client_tasks",
        )

    # ---------------------------------------------------------------- 写

    async def create(
        self,
        *,
        task_id: str,
        request_id: str,
        action: str,
        params: dict[str, object],
        now: datetime | None = None,
    ) -> LocalTask:
        """**发送前**落一行 `dispatched`。重复 `task_id` 直接失败，不静默覆盖。"""
        moment = to_rfc3339(now or utc_now())
        redacted = canonical_json(sanitize(params))
        digest = params_md5(params)

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO local_task (task_id, request_id, status, action,"
                " params_redacted_json, params_md5, created_at, updated_at)"
                " VALUES (?, ?, 'dispatched', ?, ?, ?, ?, ?)",
                (task_id, request_id, action, redacted, digest, moment, moment),
            )

        await self._writer.transaction(work)
        return LocalTask(
            task_id=task_id,
            request_id=request_id,
            status="dispatched",
            action=action,
            params_redacted_json=redacted,
            params_md5=digest,
            created_at=moment,
            updated_at=moment,
        )

    async def mark_status(self, task_id: str, status: str, *, now: datetime | None = None) -> bool:
        """推进本地状态；已终态的行**不再**迁移（终态只写一次，与 center 同口径）。

        返回是否真的改了这一行——`False` 表示「已经是终态」，调用方据此判断
        「早到/迟到的结果要不要覆盖」。
        """
        moment = to_rfc3339(now or utc_now())

        def work(conn: sqlite3.Connection) -> bool:
            updated = conn.execute(
                "UPDATE local_task SET status = ?, updated_at = ?"
                f" WHERE task_id = ? AND status NOT IN {_TERMINAL_SQL}",
                (status, moment, task_id),
            ).rowcount
            return updated > 0

        return await self._writer.transaction(work)

    async def revise_timeout_unknown(
        self, task_id: str, status: str, *, now: datetime | None = None
    ) -> bool:
        """把盘上的 `timeout_unknown` 修正为真实终态（D-2，断线重连后对齐）。

        `mark_status()` 恪守「终态只写一次」，因此**修正不了**任何已终态的行——这正是
        断线重连场景的死结：本地先写 unknown，center 后来跑完了，真实结论写不回去。

        这里开一个**唯一且极窄**的口子：只允许 `timeout_unknown → 非 unknown 的终态`。
        理由是这个状态本身就表示「当时的结论不完整」，它不是 edge 给出的结果，
        而是本地在断线时被迫下的推断；一旦有真实结果到达，推断就该让位。
        别的终态（`succeeded` / `failed` / `cancelled`）**依旧一律不可覆盖**，
        `WHERE status = 'timeout_unknown'` 就是这条边界的实现。
        """
        moment = to_rfc3339(now or utc_now())

        def work(conn: sqlite3.Connection) -> bool:
            updated = conn.execute(
                "UPDATE local_task SET status = ?, updated_at = ?"
                " WHERE task_id = ? AND status = 'timeout_unknown'",
                (status, moment, task_id),
            ).rowcount
            return updated > 0

        return await self._writer.transaction(work)

    async def get(self, task_id: str) -> LocalTask | None:
        row = await self._writer.fetch_one("SELECT * FROM local_task WHERE task_id = ?", (task_id,))
        return None if row is None else LocalTask.model_validate(dict(row))

    async def pending_after_crash(self, *, older_than: datetime | None = None) -> list[LocalTask]:
        """还没终态的行——崩溃重开后的第一条查询。

        `older_than` 给「只关心足够老的行」用；不给则返回全部非终态行。
        本方法**不**改状态、**不**重试：怎么收敛由调用方决定（`11` §3.4 末段）。
        """
        rows = await self._writer.fetch_all(
            f"SELECT * FROM local_task WHERE status NOT IN {_TERMINAL_SQL} ORDER BY updated_at DESC"
        )
        tasks = [LocalTask.model_validate(dict(row)) for row in rows]
        if older_than is None:
            return tasks
        return [item for item in tasks if parse_rfc3339(item.updated_at) < older_than]
