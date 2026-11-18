"""edge runner：双车道、有界队列、背压、进度上报（P2-05；`01` §六、`06` S7）。

三条硬约束都在这里落地：

1. **双车道隔离**（`01` §六 第 1 条）。`tcp_probe` / `http_request` 走快车道（默认并发 8），
   `exec` / `ssh_exec` 走慢车道（默认并发 2）。慢车道占满不能堵住探活——TASK-008 判的就是
   这条：慢车道被阻塞任务塞满后，`tcp_probe` 仍要在自己的 `deadline_ms` 内出结果。
2. **有界队列 + 立即背压**（TASK-009）。每条车道等待队列 32，满了**立即**回 `E_BUSY`，
   不静默排队。静默排队会让控制端误以为任务在跑，而它其实还在队里。
3. **进度上报**（`05` §4.3）。按 `heartbeat_interval_ms` 主动发 `progress`，不依赖动作
   是否产生输出。这是 center 判死的重要输入：有心跳的长任务不该被误杀（TASK-007）。

**当前已实现的 action**：`tcp_probe`（P2-06）、`exec`（P7-01）、`ssh_exec` 与
`http_request`（P7-02）。未注册的 action 由 `Runner.handle()` 明确回「不支持」，
不为它们写假实现。TASK-008 的判定方式仍是**注入阻塞 handler 占满慢车道**（§2 注 5b），
不比较绝对延迟，只判「没被慢车道堵住」。

**不做的事**：断线补传（P5-03）、解析命令输出。进程组终止由 `edge/exec.py` 负责。

设计上刻意把「车道」与「动作」解耦：`Lane` 只负责并发、队列与背压，`ActionRegistry`
负责把 `action` 映射到 handler。这样 P5-01 加动作时只动注册表，车道一行不用改。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final

from coglink.common.ids import new_request_id
from coglink.common.log import get_logger
from coglink.common.time import utc_now
from coglink.protocol.errors import ErrorCode, ErrorObject, ErrorSource
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome

logger = get_logger(__name__)

#: `11` §2.2 `edge.runtime` 的默认值；配置可覆盖，这里只做兜底。
DEFAULT_FAST_LANE: Final = 8
DEFAULT_SLOW_LANE: Final = 2
DEFAULT_QUEUE_SIZE: Final = 32


class Lane(StrEnum):
    """两条车道。归属由 `LANE_BY_ACTION` 决定，不按任务长度猜。"""

    FAST = "fast"
    SLOW = "slow"


#: action → 车道（`01` §六 第 1 条）。`tcp_probe` / `http_request` 走快车道，
#: `exec` / `ssh_exec` 走慢车道；未实现的动作不会进注册表。
LANE_BY_ACTION: Final[dict[str, Lane]] = {
    "tcp_probe": Lane.FAST,
    "http_request": Lane.FAST,
    "crip_call": Lane.FAST,
    "serial_exec": Lane.FAST,
    "exec": Lane.SLOW,
    "ssh_exec": Lane.SLOW,
    "crip_scan": Lane.SLOW,
}


# --------------------------------------------------------------------- 错误对象


def busy_error(request_id: str) -> ErrorObject:
    """车道队列满：任务**未执行**，可按退避重试（`03` §五 `E_BUSY` 行）。"""
    return ErrorObject(
        code=ErrorCode.E_BUSY,
        message="执行车道队列已满，任务未执行",
        retryable=True,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint="稍后退避重试",
    )


def unsupported_action_error(request_id: str, action: str) -> ErrorObject:
    """本轮不支持的 action：明确失败，不假装执行过（TASK-017 在 edge 侧的那一半）。"""
    return ErrorObject(
        code=ErrorCode.E_TASK_NOT_STARTED,
        message=f"当前版本不支持动作 {action}",
        retryable=True,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
        hint="升级 edge-agent，或改用 tcp_probe",
    )


def internal_error(request_id: str) -> ErrorObject:
    """handler 抛异常：归 `E_INTERNAL`，`retryable=false`（ERR-006 的口径）。"""
    return ErrorObject(
        code=ErrorCode.E_INTERNAL,
        message="动作执行失败",
        retryable=False,
        source=ErrorSource.EDGE_AGENT,
        request_id=request_id,
    )


# --------------------------------------------------------------------- 进度


@dataclass(slots=True)
class ProgressSink:
    """handler 上报进度的入口。由 runner 注入，负责组帧与发出。"""

    task_id: str
    send: Callable[[ProgressMessage], Awaitable[None]]
    started_at: datetime = field(default_factory=utc_now)

    async def report(self, phase: str, output: str | None = None) -> None:
        elapsed_ms = int((utc_now() - self.started_at).total_seconds() * 1000)
        await self.send(
            ProgressMessage(
                request_id=new_request_id(),
                task_id=self.task_id,
                phase=phase,
                elapsed_ms=elapsed_ms,
                output=output,
            )
        )


# --------------------------------------------------------------------- 动作注册表

#: handler 的签名：拿到任务与进度入口，返回结果帧。超时由 handler 自己管
#: （`timeout_ms` 是业务参数，runner 不该替它解释）。
ActionHandler = Callable[[TaskMessage, ProgressSink], Awaitable[ResultMessage]]


class ActionRegistry:
    """`action` → handler。只登记真正实现了的动作，未登记一律按「不支持」处理。"""

    def __init__(self, handlers: dict[str, ActionHandler] | None = None) -> None:
        self._handlers: dict[str, ActionHandler] = dict(handlers or {})

    def register(self, action: str, handler: ActionHandler) -> None:
        self._handlers[action] = handler

    def actions(self) -> tuple[str, ...]:
        """已注册的 action，按名字排序；`capabilities()` 据此如实上报。"""
        return tuple(sorted(self._handlers))

    def get(self, action: str) -> ActionHandler | None:
        return self._handlers.get(action)

    def lane_of(self, action: str) -> Lane | None:
        """车道归属。未登记的动作连车道都没有，直接判不支持。"""
        if action not in self._handlers:
            return None
        return LANE_BY_ACTION.get(action, Lane.SLOW)


# --------------------------------------------------------------------- 车道


class LaneBusy(Exception):
    """车道等待队列已满。带触发它的任务，便于上层组装 `E_BUSY`。"""

    def __init__(self, task: TaskMessage) -> None:
        super().__init__(f"车道队列已满：{task.task_id}")
        self.task = task


@dataclass(slots=True)
class LaneStats:
    """一条车道的当前占用，给日志与测试用。"""

    running: int = 0
    queued: int = 0
    finished: int = 0


class LaneQueue:
    """一条车道：并发上限 + 有界等待队列 + 立即背压。

    「队列满立即 `E_BUSY`」是全部意义所在：`put_nowait` 抛 `QueueFull` 就直接回错误，
    **绝不** `await queue.put()`——那会把背压变成一个不设上限的等待，正是 TASK-009 要防的。

    执行逻辑通过构造注入（`run` 参数），车道本身不认识 action、不认识协议——只认识
    「一个任务 → 一个结果帧」。这样两条车道可以共用同一份并发与背压代码。
    """

    def __init__(
        self,
        name: Lane,
        *,
        concurrency: int,
        queue_size: int,
        run: Callable[[TaskMessage], Awaitable[ResultMessage]],
    ) -> None:
        self.name = name
        self._concurrency = concurrency
        self._queue: asyncio.Queue[tuple[TaskMessage, asyncio.Future[ResultMessage]]] = (
            asyncio.Queue(maxsize=queue_size)
        )
        self._run_task = run
        self._workers: list[asyncio.Task[None]] = []
        self._stats = LaneStats()

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        for index in range(self._concurrency):
            self._workers.append(
                asyncio.create_task(self._worker(), name=f"coglink-lane-{self.name}-{index}")
            )

    async def stop(self) -> None:
        for worker in self._workers:
            worker.cancel()
        for worker in self._workers:
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        self._workers.clear()

    @property
    def stats(self) -> LaneStats:
        return LaneStats(
            running=self._stats.running,
            queued=self._queue.qsize(),
            finished=self._stats.finished,
        )

    # ---------------------------------------------------------------- 提交

    def submit(self, task: TaskMessage) -> asyncio.Future[ResultMessage]:
        """放进等待队列。满则**立即**抛 `LaneBusy`——不排队、不睡、不重试。"""
        future: asyncio.Future[ResultMessage] = asyncio.get_running_loop().create_future()
        try:
            self._queue.put_nowait((task, future))
        except asyncio.QueueFull as exc:
            raise LaneBusy(task) from exc
        return future

    # ---------------------------------------------------------------- 消费

    async def _worker(self) -> None:
        while True:
            try:
                task, future = await self._queue.get()
            except asyncio.CancelledError:
                raise
            try:
                # 调用方已放弃（超时/取消）：不必执行，但队列槽要还。
                if future.done():
                    continue
                self._stats.running += 1
                try:
                    future.set_result(await self._run_task(task))
                finally:
                    self._stats.running -= 1
                    self._stats.finished += 1
            finally:
                self._queue.task_done()


class Runner:
    """edge 侧的任务入口：选车道 → 提交 → 返回结果帧。

    只做三件事：
    - **未登记的 action** → `E_TASK_NOT_STARTED`（不是 `E_INVALID_PARAMS`：参数没问题，
      是本版本没实现这个动作）。
    - **车道队列满** → `E_BUSY`，`outcome=busy`，**不排队**（TASK-009）。
    - **正常执行** → 交给车道，结果帧原样返回。

    进度出口 `send_progress` 由 WS 客户端注入；不给就只执行、不上报（单测常见）。
    """

    def __init__(
        self,
        registry: ActionRegistry,
        *,
        fast_lane: int = DEFAULT_FAST_LANE,
        slow_lane: int = DEFAULT_SLOW_LANE,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        send_progress: Callable[[ProgressMessage], Awaitable[None]] | None = None,
    ) -> None:
        self._registry = registry
        self._send_progress = send_progress
        self._lanes: dict[Lane, LaneQueue] = {
            Lane.FAST: LaneQueue(
                Lane.FAST, concurrency=fast_lane, queue_size=queue_size, run=self._execute
            ),
            Lane.SLOW: LaneQueue(
                Lane.SLOW, concurrency=slow_lane, queue_size=queue_size, run=self._execute
            ),
        }

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        for lane in self._lanes.values():
            await lane.start()

    async def stop(self) -> None:
        for lane in self._lanes.values():
            await lane.stop()

    def lane_stats(self, lane: Lane) -> LaneStats:
        return self._lanes[lane].stats

    # ---------------------------------------------------------------- 入口

    async def handle(self, task: TaskMessage) -> ResultMessage:
        """处理一个任务帧，返回要回给 center 的 `result`。**从不抛异常。**"""
        lane = self._registry.lane_of(task.action)
        if lane is None:
            return ResultMessage(
                request_id=task.request_id,
                task_id=task.task_id,
                outcome=TaskOutcome.NOT_EXECUTED,
                error=unsupported_action_error(task.request_id, task.action),
            )
        try:
            future = self._lanes[lane].submit(task)
        except LaneBusy:
            logger.warning("车道队列已满，立即背压", lane=str(lane), task_id=task.task_id)
            return ResultMessage(
                request_id=task.request_id,
                task_id=task.task_id,
                outcome=TaskOutcome.BUSY,
                error=busy_error(task.request_id),
            )
        return await future

    # ---------------------------------------------------------------- 执行

    async def _execute(self, task: TaskMessage) -> ResultMessage:
        """真正跑 handler。异常在这里收口成 `E_INTERNAL` 结果，绝不让 worker 崩掉。

        **心跳与 handler 并行跑**：`05` §4.3 要求「不依赖命令是否产生输出」也主动上报，
        所以定时进度由这里起一个并行任务，handler 只在自己有里程碑时额外 `report()`。
        任务结束（正常或异常）都把心跳停掉，避免结果之后还在发 `progress`。
        """
        handler = self._registry.get(task.action)
        if handler is None:  # pragma: no cover - lane_of 已挡掉，防御性分支
            return ResultMessage(
                request_id=task.request_id,
                task_id=task.task_id,
                outcome=TaskOutcome.NOT_EXECUTED,
                error=unsupported_action_error(task.request_id, task.action),
            )
        sender = self._progress_sender()
        sink = ProgressSink(task_id=task.task_id, send=sender)
        heartbeat = asyncio.create_task(
            self._heartbeat(task, sink), name=f"coglink-heartbeat-{task.task_id}"
        )
        try:
            return await handler(task, sink)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - handler 异常必须变成结果帧（ERR-006）
            logger.exception("动作执行异常", task_id=task.task_id, action=task.action)
            return ResultMessage(
                request_id=task.request_id,
                task_id=task.task_id,
                outcome=TaskOutcome.FAILED,
                error=internal_error(task.request_id),
            )
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

    async def _heartbeat(self, task: TaskMessage, sink: ProgressSink) -> None:
        """按 `heartbeat_interval_ms` 主动上报；间隔为 0 或负数时不上报（调用方显式关闭）。"""
        interval = task.heartbeat_interval_ms / 1000
        if interval <= 0:
            return
        while True:
            await asyncio.sleep(interval)
            await sink.report("running")

    def _progress_sender(self) -> Callable[[ProgressMessage], Awaitable[None]]:
        """没注入发送端时退化为空操作：执行不受「能不能上报」影响。"""
        if self._send_progress is not None:
            return self._send_progress

        async def _discard(message: ProgressMessage) -> None:
            return None

        return _discard
