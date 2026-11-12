"""local-client 的任务等待者：发送前持久化 + 「先查结果，再挂起等待」（TASK-004）。

**问题**：`task` 帧发出去后，edge 可能几毫秒内就回 `result`。回包在 WS 读循环里处理，
而调用方还在自己的协程里准备 `await`。两条时间线没有先后保证，所以「先登记等待、
再发帧」也救不了场——登记发生在发帧之后，结果照样可能先到。

**解法**（`06`：「发送前持久化」）：把「这个任务存在」在发帧**之前**写进 `local_task`。
读循环收到结果时，不管等待者是否已挂上，都先把 `ResultMessage` 记进槽；等待者进场时
**先看槽里有没有**，有就直接取走，没有才挂起。于是顺序不再重要：
早到只是「先被记住」，晚到才是「挂起等」。

**超时与取消**：
- 本地 `deadline_ms` 到点 → `E_TASK_UNKNOWN`，**不可重试**（`05` §五「下发后断线」）。
  这与 center watchdog 判死是同一结论，只是触发端不同。
- 调用方取消 → 清理槽、原样上抛 `CancelledError`，**不改**任务状态；取消「请求」需由
  调用方显式发 `control(cancel)`（§5 第 5 条：本轮取消无 Agent 侧入口）。

**不做的事**：不自动重试（TASK-003）、不猜结果、不把 `timeout_unknown` 降级成可重试。
"""

from __future__ import annotations

import asyncio
from typing import Final

from pydantic import BaseModel, ConfigDict

from coglink.client.tasks import LocalTask, LocalTaskStore
from coglink.common.log import get_logger
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskOutcome

logger = get_logger(__name__)

#: 本地等不到结果时的统一结论（`05` §五「下发后断线」；`04` §2.1 同口径）。
_LOCAL_TIMEOUT_MESSAGE: Final = "任务结果未知：已下发但本地未在截止时间前收到结果"
_LOCAL_TIMEOUT_HINT: Final = "请人工确认设备现场后再决定是否重新执行"

#: `result.outcome` → 本地 `local_task.status`（与 center `_STATUS_BY_OUTCOME` 同映射）。
_STATUS_BY_OUTCOME: Final[dict[TaskOutcome, str]] = {
    TaskOutcome.SUCCEEDED: "succeeded",
    TaskOutcome.FAILED: "failed",
    TaskOutcome.NOT_EXECUTED: "failed",
    TaskOutcome.UNKNOWN: "timeout_unknown",
    TaskOutcome.BUSY: "failed",
    TaskOutcome.CANCELLED: "cancelled",
}


def local_timeout_error(request_id: str) -> ErrorObject:
    """本地等待超时的错误对象：`E_TASK_UNKNOWN`，**永不可重试**。

    `request_id` 必须由调用方传入入口那一个（ERR-002：入口生成、全链路一致），
    不能在这里新造——新造会让同一次调用在审计里出现两个 ID。
    """
    return ErrorObject(
        code=ErrorCode.E_TASK_UNKNOWN,
        message=_LOCAL_TIMEOUT_MESSAGE,
        retryable=False,
        source=ErrorSource.LOCAL_CLIENT,
        request_id=request_id,
        hint=_LOCAL_TIMEOUT_HINT,
    )


class WaitOutcome(BaseModel):
    """`wait()` 的返回值：要么是收到的结果帧，要么是本地超时的错误对象。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result: ResultMessage | None = None
    error: ErrorObject | None = None

    @property
    def arrived(self) -> bool:
        """是否真的收到了 `result`（本地超时不算）。"""
        return self.result is not None


class TaskWaiter:
    """在途任务表。内存里只有 `asyncio.Future`，落盘在 `LocalTaskStore`。"""

    def __init__(self, store: LocalTaskStore) -> None:
        self._store = store
        self._slots: dict[str, asyncio.Future[ResultMessage]] = {}

    @property
    def pending_count(self) -> int:
        return len(self._slots)

    # ---------------------------------------------------------------- 登记

    async def prepare(
        self,
        *,
        task_id: str,
        request_id: str,
        action: str,
        params: dict[str, object],
    ) -> LocalTask:
        """**发帧之前**调用：先落盘，再建在途槽。

        顺序在这里是硬要求：盘必须先落，槽可以稍后才有结果进来（早到的结果就是靠
        「槽已存在」被记住的）。所以先 `store.create` 再建槽。
        """
        task = await self._store.create(
            task_id=task_id,
            request_id=request_id,
            action=action,
            params=params,
        )
        self._slots[task_id] = asyncio.get_running_loop().create_future()
        return task

    # ---------------------------------------------------------------- 收结果

    async def deliver(self, message: ResultMessage) -> bool:
        """WS 读循环收到 `result` 时调用；把本地状态推进到终态。

        返回 `False` 表示这个 `task_id` 从未登记过（协议外的结果）。那种情况下
        **不落盘、不猜**，由调用方记日志——凭空造一行 `local_task` 会污染审计。
        """
        slot = self._slots.get(message.task_id)
        if slot is None:
            return False
        await self._store.mark_status(message.task_id, _STATUS_BY_OUTCOME[message.outcome])
        if not slot.done():
            slot.set_result(message)
        return True

    # ---------------------------------------------------------------- 等

    async def wait(
        self, task_id: str, *, request_id: str, timeout_seconds: float | None
    ) -> WaitOutcome:
        """等 `result` 或超时；调用方取消时原样上抛 `CancelledError`。

        槽在 `prepare` 就建好了，所以「结果早到」在这里表现为 `future` 已 `done`，
        `await` 立刻返回——这正是 TASK-004 要证明的行为。
        """
        slot = self._slots.get(task_id)
        if slot is None:
            raise KeyError(f"任务未登记：{task_id}")

        try:
            if timeout_seconds is None:
                return WaitOutcome(result=await slot)
            return WaitOutcome(result=await asyncio.wait_for(slot, timeout=timeout_seconds))
        except TimeoutError:
            await self._store.mark_status(task_id, "timeout_unknown")
            return WaitOutcome(error=local_timeout_error(request_id))
        finally:
            self._slots.pop(task_id, None)

    # ---------------------------------------------------------------- 收尾

    def forget(self, task_id: str) -> None:
        """丢掉一个槽（发帧失败、调用方放弃时用）。**不碰**落盘行。"""
        self._slots.pop(task_id, None)

    async def abandon_all(self) -> list[str]:
        """连接断开时把所有在途任务收敛成 `timeout_unknown`（`05` §五「下发后断线」）。

        这是客户端唯一能下的结论：帧已经发出去了，不知道 edge 执行到哪一步，所以只能
        unknown、只能 `retryable=false`——把它降级成「失败可重试」会诱导用户在设备
        可能已经执行的情况下再发一次（`01` §五 的核心不变式）。

        `request_id` 复用该任务原先登记的那个（ERR-002：入口生成、全链路一致），
        不在这里新造。
        """
        pending: list[tuple[str, asyncio.Future[ResultMessage], str]] = []
        for task_id, slot in list(self._slots.items()):
            task = await self._store.get(task_id)
            if task is not None:
                pending.append((task_id, slot, task.request_id))
        for task_id, slot, request_id in pending:
            await self._store.mark_status(task_id, "timeout_unknown")
            # **不** pop 槽：等待者可能还没进场（结果早到也是合法顺序），
            # 槽留着它才能取到这条 unknown。取走时由 `wait()` 的 finally 清理。
            if not slot.done():
                slot.set_result(
                    ResultMessage(
                        request_id=request_id,
                        task_id=task_id,
                        outcome=TaskOutcome.UNKNOWN,
                        error=local_timeout_error(request_id),
                    )
                )
        if pending:
            logger.warning("连接断开：在途任务收敛为 unknown", count=len(pending))
        return [task_id for task_id, _, _ in pending]
