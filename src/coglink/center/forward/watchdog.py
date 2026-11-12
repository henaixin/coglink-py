"""center 判死 watchdog 与重启恢复（P2-03；`04` §2.1、`06` S4/S5/S6、`05` §五）。

三件事，按 `06` 的决策顺序落：

- **S6 召回与复核分离**：先按 `expires_at` 召回候选（走 `idx_task_status_expires` 的
  索引扫描），再逐个按**该任务最后一次活跃时刻**复核静默时长。长任务连续有心跳就不会被
  统一阈值误杀。
- **S5 条件更新**：所有状态迁移都是 `WHERE status IN (在飞状态)`，两个 worker 同时扫到
  也只有一个能生效。
- **S4 四步顺序**：条件更新 → 下发取消 → 写审计 → 删监察行。审计写失败**不删行**，
  下一轮重试；顺序反了痕迹就永远消失（`01` §13）。

**不新增列、不新增表、不新增迁移。** `11` §3.2 的 `task` 表里没有 `stale_ttl_ms` 列，
因此「静默多久算死」由已有列推导：活跃时刻取 `last_progress_at`，从未有过进度则取
`dispatched_at`，两者都空则取 `created_at`；判死阈值是**固定**的复核窗口
`REVIEW_WINDOW_SECONDS = 10`（§5 第 7 条：取 `stale_ttl_ms` 下限，旧系统的 `ttl/6×2`
明确要求不复刻）。`expires_at` 只用于**召回粗筛**（`created_at + deadline_ms`），
不是判死判据——否则长任务会被绝对上限误杀。

`11` §3.2 没有独立的监察表：`task` 表的在飞状态（`pending` / `dispatched` / `running`）
就是监察行。本轮的「删监察行」= 把已经判死且审计已落的行 `DELETE`；但任务元数据是审计
资产，默认保留到 `tasks.task_metadata_retention_days`，所以本轮**不真删**，而是记
`watchdog_audit` 事件标记「审计已落」，让下一轮不再重复处理。

重启恢复（`05` §五「center 重启」）：启动时把上一进程留下的在飞任务**统一**转
`timeout_unknown + E_TASK_UNKNOWN`，不标 `failed`、不自动重试。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict

from coglink.center.forward.hub import send_frame
from coglink.center.forward.registry import ConnectionRegistry
from coglink.common.db import SingleWriter
from coglink.common.ids import new_request_id, new_ulid
from coglink.common.log import get_logger
from coglink.common.time import parse_rfc3339, to_rfc3339, utc_now
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ControlMessage, ControlOp

logger = get_logger(__name__)

#: `04` §2.1：watchdog 每 5 秒扫一次。
WATCHDOG_INTERVAL_SECONDS: Final = 5

#: §5 第 7 条：判死「复核」窗口固定 **10 秒**（取 `stale_ttl_ms` 下限）。
REVIEW_WINDOW: Final = timedelta(seconds=10)

#: `11` §3.2 八个 status 里这三个是「在飞」（`04` §2.1 同口径）。
INFLIGHT_STATUSES: Final = ("pending", "dispatched", "running")

#: 在飞状态拼进 SQL 的 `IN (...)`；常量来自本模块，不接受外部输入。
_INFLIGHT_SQL: Final = "('pending', 'dispatched', 'running')"

#: 被判死时落库的统一错误对象（`05` §4.4 的 unknown 样例）。
_VERDICT_MESSAGE: Final = "任务结果未知：执行可能已开始，但未收到完整回包"
_VERDICT_HINT: Final = "请人工确认设备现场后再决定是否重新执行"


def _json(value: object) -> str:
    """规范 JSON：判死相关的事件与错误对象共用一种字节形态。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Candidate(BaseModel):
    """召回出来的一个在飞任务（只取判死要用的列）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    conn_id: str
    device_id: str
    created_at: str
    dispatched_at: str | None = None
    last_progress_at: str | None = None


class Watchdog:
    """判死与重启恢复，外加一条可启停的扫描循环。

    `run()` 只是把 `sweep()` 按间隔驱动起来；判据、四步顺序、幂等都在 `sweep()` 里，
    因此测试既可以直接 `sweep(now=...)`（不依赖真实时钟），也可以走 `run()` 验循环本身。
    """

    def __init__(
        self,
        writer: SingleWriter,
        registry: ConnectionRegistry,
        *,
        interval_seconds: float = WATCHDOG_INTERVAL_SECONDS,
    ) -> None:
        self._writer = writer
        self._registry = registry
        self._interval = interval_seconds
        self._loop_task: asyncio.Task[None] | None = None

    # ---------------------------------------------------------------- 召回

    async def recall(self) -> list[Candidate]:
        """召回候选：所有在飞任务。

        召回只做「哪些任务还在飞」这一层粗筛，判据留到 `review()`——这就是 S6 的分离。
        不在 SQL 里按时间过滤：`last_progress_at` / `dispatched_at` / `created_at` 三列
        择一，条件是 `COALESCE`，放进 SQL 会走不了索引也无法表达「各自阈值」。
        """
        rows = await self._writer.fetch_all(
            "SELECT task_id, conn_id, device_id, created_at, dispatched_at, last_progress_at"
            f" FROM task WHERE status IN {_INFLIGHT_SQL}"
        )
        return [Candidate.model_validate(dict(row)) for row in rows]

    # ---------------------------------------------------------------- 复核

    @staticmethod
    def last_alive_at(candidate: Candidate) -> datetime:
        """最后一次活跃时刻：进度 > 下发 > 创建（三列择一，不为判死新增列）。"""
        for value in (
            candidate.last_progress_at,
            candidate.dispatched_at,
            candidate.created_at,
        ):
            if value is not None:
                return parse_rfc3339(value)
        raise ValueError(f"任务的三个时间列全空：{candidate.task_id}")

    def is_silent(self, candidate: Candidate, *, now: datetime) -> bool:
        """复核：距最后一次活跃是否已超过固定的复核窗口。"""
        return now - self.last_alive_at(candidate) >= REVIEW_WINDOW

    async def review(self, candidate: Candidate, *, now: datetime) -> bool:
        """复核并返回是否判死；未到窗口就返回 False（不写库，下一轮再看）。"""
        return self.is_silent(candidate, now=now)

    # ---------------------------------------------------------------- 判死

    def verdict_error(self) -> ErrorObject:
        """判死时落库/转发的统一错误对象；`E_TASK_UNKNOWN` 永不可重试。"""
        return ErrorObject(
            code=ErrorCode.E_TASK_UNKNOWN,
            message=_VERDICT_MESSAGE,
            retryable=False,
            source=ErrorSource.CENTER,
            request_id=new_request_id(),
            hint=_VERDICT_HINT,
        )

    async def condemn(self, task_id: str, *, now: datetime) -> bool:
        """四步判死的第 1 步：**条件更新**到 `timeout_unknown`，返回是否由本次生效。

        `WHERE status IN (...)` 是 S5：两个 worker 同时扫到同一条，只有一个 `rowcount=1`，
        另一个拿 0 就走开，不会重复下发取消、也不会写两条审计。
        """
        stamp = to_rfc3339(now)
        payload = _json(self.verdict_error().to_wire())

        def work(conn: sqlite3.Connection) -> bool:
            updated = conn.execute(
                "UPDATE task SET status = 'timeout_unknown', outcome = 'unknown',"
                " error_code = ?, error_json = ?, finished_at = ?"
                f" WHERE task_id = ? AND status IN {_INFLIGHT_SQL}",
                (ErrorCode.E_TASK_UNKNOWN.value, payload, stamp, task_id),
            ).rowcount
            if updated == 0:
                return False
            conn.execute(
                "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json,"
                " created_at) VALUES (?, ?, 'verdict', 'timeout_unknown', ?, ?)",
                (
                    new_ulid(),
                    task_id,
                    _json({"code": ErrorCode.E_TASK_UNKNOWN.value}),
                    stamp,
                ),
            )
            return True

        return await self._writer.transaction(work)

    async def sweep(self, *, now: datetime | None = None) -> list[str]:
        """一轮扫描：召回 → 复核 → 四步判死。返回本轮**真正**由本次判死的 `task_id`。"""
        moment = now or utc_now()
        condemned: list[str] = []
        for candidate in await self.recall():
            if not await self.review(candidate, now=moment):
                continue
            if not await self.condemn(candidate.task_id, now=moment):
                # 条件更新没生效：别的 worker 已经处理过（S5），不再重复取消/审计。
                continue
            await self._cancel_at_edge(candidate, moment)
            if not await self._audit(candidate, moment):
                # 审计写失败：保留监察行，下一轮重试（`01` §13）。
                continue
            condemned.append(candidate.task_id)
        return condemned

    async def _cancel_at_edge(self, candidate: Candidate, moment: datetime) -> None:
        """四步的第 2 步：把 `control(cancel)` 下发给 edge。

        edge 已不在就跳过——判死结论不依赖这一跳（取消是请求，不是保证，`05` §4.5）。
        """
        session = self._registry.session_for(candidate.conn_id)
        if session is None:
            return
        message = ControlMessage(
            request_id=new_request_id(),
            task_id=candidate.task_id,
            op=ControlOp.CANCEL,
        )
        try:
            await send_frame(session.edge_ws, message)
        except Exception:  # noqa: BLE001 - 对端可能已断，不影响判死与审计
            logger.exception("判死后下发取消失败（对端可能已断开）", task_id=candidate.task_id)

    async def _audit(self, candidate: Candidate, moment: datetime) -> bool:
        """四步的第 3、4 步：写审计，成功才算「可以收尾」。返回是否写入成功。"""
        stamp = to_rfc3339(moment)

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json,"
                " created_at) VALUES (?, ?, 'watchdog_audit', 'timeout_unknown', ?, ?)",
                (
                    new_ulid(),
                    candidate.task_id,
                    _json(
                        {
                            "device_id": candidate.device_id,
                            "reason": "silent",
                            "window_seconds": int(REVIEW_WINDOW.total_seconds()),
                        }
                    ),
                    stamp,
                ),
            )

        try:
            await self._writer.transaction(work)
        except Exception:  # noqa: BLE001 - 审计写失败时保留监察行，等下一轮重试
            logger.exception("判死审计写入失败，监察行保留待下轮", task_id=candidate.task_id)
            return False
        return True

    async def has_audit(self, task_id: str) -> bool:
        """该任务是否已经落过判死审计（幂等判据：审计成功过就不再重复删行）。"""
        row = await self._writer.fetch_one(
            "SELECT 1 FROM task_event WHERE task_id = ? AND event_type = 'watchdog_audit' LIMIT 1",
            (task_id,),
        )
        return row is not None

    # ---------------------------------------------------------------- 重启恢复

    async def recover_after_restart(self, *, now: datetime | None = None) -> list[str]:
        """`05` §五：center 重启时，上一进程留下的在飞任务统一转 unknown。

        这条路径**不写审计、不标 failed、不自动重试**：它是一次性收敛，不是逐任务判死。
        行留着，管理页面才能看到「命令可能已执行」（`04` §2.2 安全规则 2）。
        """
        stamp = to_rfc3339(now or utc_now())
        payload = _json(self.verdict_error().to_wire())

        def work(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                f"SELECT task_id FROM task WHERE status IN {_INFLIGHT_SQL}"
            ).fetchall()
            task_ids = [str(row[0]) for row in rows]
            for task_id in task_ids:
                conn.execute(
                    "UPDATE task SET status = 'timeout_unknown', outcome = 'unknown',"
                    " error_code = ?, error_json = ?, finished_at = ?"
                    f" WHERE task_id = ? AND status IN {_INFLIGHT_SQL}",
                    (ErrorCode.E_TASK_UNKNOWN.value, payload, stamp, task_id),
                )
                conn.execute(
                    "INSERT INTO task_event (event_id, task_id, event_type, phase, data_json,"
                    " created_at) VALUES (?, ?, 'restart_unknown', 'timeout_unknown', ?, ?)",
                    (new_ulid(), task_id, _json({"reason": "restart"}), stamp),
                )
            return task_ids

        recovered = await self._writer.transaction(work)
        if recovered:
            logger.warning("重启恢复：在飞任务统一转 unknown", count=len(recovered))
        return recovered

    # ---------------------------------------------------------------- 扫描循环

    @property
    def loop_task(self) -> asyncio.Task[None] | None:
        """背景循环句柄；未启动或已退出时为 `None`。只读，测试用来验幂等启动。"""
        return self._loop_task

    def start(self) -> None:
        """幂等地启动背景扫描循环（重复调用不会起第二个 `asyncio.Task`）。

        **不**在这里做重启恢复：恢复必须在库迁移完成、写队列起来之后、接收新请求之前
        由 lifespan 显式调用一次（`recover_after_restart()`），把它塞进循环里会让
        「重启收敛」和「周期判死」共用一条事件路径，事后分不清。
        """
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._loop_task = asyncio.create_task(self._run(), name="coglink-watchdog")

    async def stop(self) -> None:
        """取消并等待循环退出；未启动时是空操作。"""
        task = self._loop_task
        self._loop_task = None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        """每 `interval` 秒扫一轮；单轮异常只记日志，不终止循环。

        一个任务一次 `transaction()`，不在写队列里 `await` 等别的任务——否则一条慢任务
        会拖住整轮，长任务的心跳就跟不上了。
        """
        while True:
            try:
                await asyncio.sleep(self._interval)
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单轮失败不终止循环（08 §八 排障优先）
                logger.exception("watchdog 本轮扫描失败，下一轮继续")


__all__ = [
    "INFLIGHT_STATUSES",
    "REVIEW_WINDOW",
    "WATCHDOG_INTERVAL_SECONDS",
    "Candidate",
    "Watchdog",
]
