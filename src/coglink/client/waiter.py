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
from dataclasses import dataclass
from typing import Final

from pydantic import BaseModel, ConfigDict

from coglink.client.tasks import LocalTask, LocalTaskStore
from coglink.common.log import get_logger
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ResultMessage, TaskOutcome

logger = get_logger(__name__)


class _TaskFailed(Exception):
    """内部信号：`error` 帧已经把这次等待收敛为失败。

    用异常而不是「往 `ResultMessage` 里塞一个假 outcome」：`error` 帧不是结果帧，
    协议上没有对应 `TaskOutcome`；硬造一个 `failed` 会让调用方以为 edge 执行过了。
    """

    def __init__(self, error: ErrorObject) -> None:
        super().__init__(error.message)
        self.error = error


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

#: `error.code` → 本地 `local_task.status`。center 在**入口**拒绝任务时回的是 `error` 帧，
#: 此时任务根本没下发，本地不该记 `timeout_unknown`（那是「发出去但不知道结果」）。
#:
#: 映射依据是「这个码是否意味着已下发」：
#: - `E_TASK_NOT_STARTED` → `timeout_not_started`（`05` §五：确定未执行）
#: - `E_INVALID_PARAMS` / `E_TTL_EXCEED` → `failed`（center 在落库前就拒了，任务不存在）
#: - `E_DEVICE_OFFLINE` / `E_SESSION_EXPIRED` / `E_SESSION_PEER_GONE` → `timeout_not_started`
#:   （可重试的「没发出去」，与 `not_started_error()` 同口径）
#: - 其余一律 `failed`：收到了明确的失败结论，就不该含糊成 unknown。
_STATUS_BY_ERROR_CODE: Final[dict[ErrorCode, str]] = {
    ErrorCode.E_TASK_NOT_STARTED: "timeout_not_started",
    ErrorCode.E_DEVICE_OFFLINE: "timeout_not_started",
    ErrorCode.E_SESSION_EXPIRED: "timeout_not_started",
    ErrorCode.E_SESSION_PEER_GONE: "timeout_not_started",
    ErrorCode.E_INVALID_PARAMS: "failed",
    ErrorCode.E_TTL_EXCEED: "failed",
    ErrorCode.E_SESSION_FOREIGN: "failed",
    ErrorCode.E_CONFLICT: "failed",
    ErrorCode.E_BUSY: "failed",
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


@dataclass
class _Slot:
    """一个在途任务的内存状态。

    **槽的生命周期与调用方等待的生命周期是两件事**，这是 D-2 的要害：

    - 槽活到「有确定结论」为止（收到 result / 收到 error / 显式 cleanup）；
    - 调用方 `wait()` 只等到它自己愿意等的那一刻，返回后**不再拥有**这个槽。

    早先二者绑在一起，`wait()` 的 `finally` 会把槽删掉，于是「断线后 center 跑完了、
    重连后迟到的 result 回来」时已经没有槽可投递，任务永久停在 `timeout_unknown`。
    """

    task_id: str
    request_id: str
    future: asyncio.Future[ResultMessage]
    #: 已经在盘上落成 `timeout_unknown`。只有这种状态允许被迟到结果**修正**一次
    #: （见 `TaskWaiter.deliver`），其他终态一律不可覆盖。
    abandoned: bool = False


class TaskWaiter:
    """在途任务表。内存里只有 `asyncio.Future`，落盘在 `LocalTaskStore`。"""

    def __init__(self, store: LocalTaskStore) -> None:
        self._store = store
        self._slots: dict[str, _Slot] = {}
        #: `request_id → task_id`。`error` 帧只带 `request_id`、不带 `task_id`
        #: （`ErrorObject` 的 7 个字段里没有它），所以必须靠这条反向索引对齐。
        self._by_request: dict[str, str] = {}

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
        self._slots[task_id] = _Slot(
            task_id=task_id,
            request_id=request_id,
            future=asyncio.get_running_loop().create_future(),
        )
        self._by_request[request_id] = task_id
        return task

    # ---------------------------------------------------------------- 收结果

    async def deliver(self, message: ResultMessage) -> bool:
        """WS 读循环收到 `result` 时调用；把本地状态推进到终态。

        返回 `False` 表示这个 `task_id` 从未登记过（协议外的结果）或已经彻底收尾。
        第一种情况下**不落盘、不猜**，由调用方记日志——凭空造一行 `local_task` 会污染审计。

        **迟到结果可以修正 `timeout_unknown`**（D-2）。断线时本地只能下 unknown 这个
        结论，但 center 那边的任务可能已经跑完；重连后它的 `result` 一到，真实结论就
        必须能写回去。修正范围**严格限定**在 `timeout_unknown → 真实终态` 这一次，
        其余终态（`succeeded` / `failed` / `cancelled`）仍然只写一次。
        """
        slot = self._slots.get(message.task_id)
        status = _STATUS_BY_OUTCOME[message.outcome]
        if slot is None:
            # 槽没了，但盘上可能还留着一条断线时的 unknown——那是 D-2 的补充路径：
            # 调用方早就放弃了（槽已收尾），迟到结果仍应把 unknown 修成真实终态。
            return await self._revise_abandoned(message.task_id, status)
        written = await self._store.mark_status(message.task_id, status)
        if not written and slot.abandoned:
            written = await self._revise_abandoned(message.task_id, status)
        if not slot.future.done():
            slot.future.set_result(message)
        return written

    async def fail(self, task_id: str, error: ErrorObject) -> bool:
        """用 `error` 帧把等待**立刻**收敛为失败，并带回 center 给的那个码（D-1）。

        为什么必须走这条路径：center 在入口拒绝任务时（非法 action、参数不合法、
        TTL 超限）**不建 task 行、不下发**，只回一帧 `error`。读循环以前把它记成一行
        warning 就过去了，于是本地只能等超时，然后把「明确拒绝」说成「结果未知」——
        这正好抹掉了 `01` §五 的核心不变式「没发出去 ≠ 不知道执没执行」。

        `error` 的 `retryable` 原样保留：它由码表决定（ERR-001a），本地不重算。
        """
        slot = self._slots.get(task_id)
        if slot is None:
            return False
        status = _STATUS_BY_ERROR_CODE.get(error.code, "failed")
        await self._store.mark_status(task_id, status)
        if not slot.future.done():
            slot.future.set_exception(_TaskFailed(error))
            # 取走异常标记：`wait()` 里会 `await` 它并转成 `WaitOutcome`；
            # 若此刻没有任何人在等（早到的错误帧），必须自己消费掉，否则 asyncio
            # 会在 GC 时报「Future exception was never retrieved」。
            slot.future.exception()
        return True

    async def _revise_abandoned(self, task_id: str, status: str) -> bool:
        """把盘上的 `timeout_unknown` 修正为真实终态。**只动这一种状态。**"""
        if status == "timeout_unknown":
            return False
        return await self._store.revise_timeout_unknown(task_id, status)

    # ---------------------------------------------------------------- 等

    async def wait(
        self, task_id: str, *, request_id: str, timeout_seconds: float | None
    ) -> WaitOutcome:
        """等 `result`、`error` 或超时；调用方取消时原样上抛 `CancelledError`。

        槽在 `prepare` 就建好了，所以「结果早到」在这里表现为 `future` 已 `done`，
        `await` 立刻返回——这正是 TASK-004 要证明的行为。

        **返回后不删槽**（D-2）：调用方等到的是「它愿意等的那个时刻」的结论，而任务本身
        可能还没结束。槽交给 `release()` 显式收尾，这样断线重连后迟到的结果仍有地方可投。
        """
        slot = self._slots.get(task_id)
        if slot is None:
            raise KeyError(f"任务未登记：{task_id}")

        try:
            if timeout_seconds is None:
                return WaitOutcome(result=await slot.future)
            # `shield`：超时只结束**这一次等待**，不该把槽里的 future 一起取消——
            # 槽要活过调用方的等待，迟到的结果才有地方可投（D-2）。
            shielded = asyncio.shield(slot.future)
            return WaitOutcome(result=await asyncio.wait_for(shielded, timeout_seconds))
        except _TaskFailed as exc:
            return WaitOutcome(error=exc.error)
        except TimeoutError:
            await self._store.mark_status(task_id, "timeout_unknown")
            slot.abandoned = True
            return WaitOutcome(error=local_timeout_error(request_id))

    def release(self, task_id: str) -> None:
        """收尾一个槽（调用方已拿到结论、且不再需要迟到结果时）。

        `wait()` 不再自动调用它：断线重连的场景恰恰需要槽活过 `wait()` 返回。
        由 `LjbTools.ljb_call` 在拿到终态后调用，避免槽无限增长。
        """
        slot = self._slots.pop(task_id, None)
        if slot is not None:
            self._by_request.pop(slot.request_id, None)

    def task_id_for_request(self, request_id: str) -> str | None:
        """`error` 帧只带 `request_id`；用它反查是哪条任务（D-1 的对齐依据）。"""
        return self._by_request.get(request_id)

    # ---------------------------------------------------------------- 收尾

    def forget(self, task_id: str) -> None:
        """丢掉一个槽（发帧失败、调用方放弃时用）。**不碰**落盘行。"""
        self.release(task_id)

    async def abandon_all(self) -> list[str]:
        """连接断开时把所有在途任务收敛成 `timeout_unknown`（`05` §五「下发后断线」）。

        这是客户端唯一能下的结论：帧已经发出去了，不知道 edge 执行到哪一步，所以只能
        unknown、只能 `retryable=false`——把它降级成「失败可重试」会诱导用户在设备
        可能已经执行的情况下再发一次（`01` §五 的核心不变式）。

        `request_id` 复用该任务原先登记的那个（ERR-002：入口生成、全链路一致），
        不在这里新造。

        **槽不 pop、索引不删**（D-2）：断线只是「这一次连接给不出结论」，任务本身还没
        结束。重连后迟到的 `result` 要靠这个槽找到归属，并把 unknown 修正成真实终态。
        """
        pending: list[tuple[_Slot, str]] = []
        for task_id, slot in list(self._slots.items()):
            task = await self._store.get(task_id)
            if task is not None:
                pending.append((slot, task.request_id))
        for slot, request_id in pending:
            await self._store.mark_status(slot.task_id, "timeout_unknown")
            slot.abandoned = True
            # **不** pop 槽：等待者可能还没进场（结果早到也是合法顺序），
            # 槽留着它才能取到这条 unknown。取走时由 `wait()` 的 finally 清理。
            if not slot.future.done():
                slot.future.set_result(
                    ResultMessage(
                        request_id=request_id,
                        task_id=slot.task_id,
                        outcome=TaskOutcome.UNKNOWN,
                        error=local_timeout_error(request_id),
                    )
                )
        if pending:
            logger.warning("连接断开：在途任务收敛为 unknown", count=len(pending))
        return [slot.task_id for slot, _ in pending]
