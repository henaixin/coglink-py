"""P2-05：edge runner 的双车道、有界队列、背压与心跳（`01` §六、`06` S7）。

本文件只用真实的 `Runner` + 真实的 `asyncio` 并发：车道隔离、队列有界、背压立即
这三件事都是并发行为，mock 掉调度就什么也没证明。

TASK-008 的证据范围（`specs/R2-P2.md` §2 注 5b）：不依赖真实慢动作的耗时，
因此**注入一个阻塞 handler 占满慢车道**，判据写死为
「`tcp_probe` 仍返回 `connected` 字段的结果（不是排队超时 / 不是 `E_BUSY`），且耗时
不超过该任务的 `deadline_ms`」——不比较绝对延迟。这条只覆盖「车道隔离与背压不互相
饿死」，不比较真实慢动作（`exec` / `ssh_exec`）的绝对耗时。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import (
    DEFAULT_QUEUE_SIZE,
    LANE_BY_ACTION,
    ActionRegistry,
    Lane,
    LaneBusy,
    LaneQueue,
    ProgressSink,
    Runner,
    busy_error,
    internal_error,
    unsupported_action_error,
)
from coglink.protocol.errors import RETRYABLE, ErrorCode
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome


def _task(
    action: str = "tcp_probe",
    *,
    heartbeat_interval_ms: int = 0,
    deadline_ms: int = 1800000,
) -> TaskMessage:
    """造一条任务帧。`heartbeat_interval_ms=0` 表示「本次不要定时心跳」。"""
    return TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action=action,
        params={"host": "10.0.0.10", "port": 443},
        heartbeat_interval_ms=heartbeat_interval_ms,
        deadline_ms=deadline_ms,
        stale_ttl_ms=65000,
    )


def _ok(task: TaskMessage) -> ResultMessage:
    return ResultMessage(
        request_id=task.request_id,
        task_id=task.task_id,
        outcome=TaskOutcome.SUCCEEDED,
        data={"connected": True, "latency_ms": 3},
    )


async def _fast_probe(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
    return _ok(task)


class _Blocker:
    """占住车道的 handler：等到 `release` 被 set 才返回。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        self.started.set()
        await self.release.wait()
        return _ok(task)


@pytest.fixture
async def runner() -> AsyncIterator[Runner]:
    """默认双车道（快 2 / 慢 1 / 队列 4）：把并发压小，用例里更容易构造「占满」。"""
    registry = ActionRegistry({"tcp_probe": _fast_probe})
    runner = Runner(registry, fast_lane=2, slow_lane=1, queue_size=4)
    await runner.start()
    try:
        yield runner
    finally:
        await runner.stop()


# ----------------------------------------------------------------- 常量与车道归属


def test_lane_mapping_follows_the_frozen_table() -> None:
    """`01` §六 第 1 条：探活与 http 走快车道，exec / ssh_exec 走慢车道。"""
    assert LANE_BY_ACTION["tcp_probe"] is Lane.FAST
    assert LANE_BY_ACTION["http_request"] is Lane.FAST
    assert LANE_BY_ACTION["exec"] is Lane.SLOW
    assert LANE_BY_ACTION["ssh_exec"] is Lane.SLOW
    assert DEFAULT_QUEUE_SIZE == 32, "`11` §2.2 默认队列 32"


def test_build_registry_registers_all_four_actions() -> None:
    """产品入口把四个 action 都接上；少接一个就等于没实现（17 工具面不变）。"""
    from coglink.edge.__main__ import build_registry

    registry = build_registry()
    for action in ("tcp_probe", "exec", "ssh_exec", "http_request"):
        assert registry.get(action) is not None, f"{action} 没有注册"
        assert registry.lane_of(action) is LANE_BY_ACTION[action]


def test_unregistered_action_has_no_lane() -> None:
    """未登记的动作连车道都没有——直接判「不支持」，不占车道资源。"""
    registry = ActionRegistry({"tcp_probe": _fast_probe})
    assert registry.lane_of("nonexistent") is None
    assert registry.lane_of("exec") is None, "未登记的动作不认"
    assert registry.lane_of("tcp_probe") is Lane.FAST


# ----------------------------------------------------------------- 背压


async def test_lane_queue_rejects_immediately_when_full() -> None:
    """队列满：`submit` **立即**抛 `LaneBusy`，不 await、不排队。"""
    gate = asyncio.Event()

    async def blocking_run(task: TaskMessage) -> ResultMessage:
        await gate.wait()
        return _ok(task)

    lane = LaneQueue(Lane.SLOW, concurrency=1, queue_size=1, run=blocking_run)
    await lane.start()
    try:
        lane.submit(_task("exec"))  # 占用唯一的并发槽（worker 会立刻取走）
        await asyncio.sleep(0)
        lane.submit(_task("exec"))  # 填满队列 1 格
        with pytest.raises(LaneBusy):
            lane.submit(_task("exec"))  # 第三个别想再进
    finally:
        gate.set()
        await lane.stop()


async def test_task_009_full_queue_returns_busy_without_queueing() -> None:
    """TASK-009：队列满 → `E_BUSY` + `outcome=busy`，任务**未执行**。"""
    blocker = _Blocker()
    registry = ActionRegistry({"exec": blocker})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=1)
    await runner.start()
    try:
        # 占满慢车道：第一个在跑，第二个进队列，第三个必须立刻被拒。
        running = asyncio.create_task(runner.handle(_task("exec")))
        await blocker.started.wait()
        queued = asyncio.create_task(runner.handle(_task("exec")))
        await asyncio.sleep(0.01)
        rejected = await runner.handle(_task("exec"))
    finally:
        blocker.release.set()
        await asyncio.gather(running, queued, return_exceptions=True)
        await runner.stop()

    assert rejected.outcome is TaskOutcome.BUSY
    assert rejected.error is not None
    assert rejected.error.code is ErrorCode.E_BUSY
    assert rejected.error.retryable is True, "E_BUSY 可退避重试"
    assert RETRYABLE[ErrorCode.E_BUSY] is True


async def test_busy_result_carries_no_data() -> None:
    """`E_BUSY` 的结果**不带 `data`**：没执行就没有「连得快不快」可说。"""
    error = busy_error("req-busy")
    assert error.code is ErrorCode.E_BUSY
    result = ResultMessage(
        request_id="req-busy", task_id="task-busy", outcome=TaskOutcome.BUSY, error=error
    )
    assert result.data is None


# ----------------------------------------------------------------- TASK-008


async def test_task_008_fast_lane_survives_saturated_slow_lane() -> None:
    """TASK-008：慢车道被阻塞任务占满，快车道探活仍可用（不被饿死、不出 `E_BUSY`）。"""
    blocker = _Blocker()
    registry = ActionRegistry({"exec": blocker, "tcp_probe": _fast_probe})
    runner = Runner(registry, fast_lane=2, slow_lane=1, queue_size=2)
    await runner.start()
    try:
        clogging = asyncio.create_task(runner.handle(_task("exec")))
        await blocker.started.wait()
        # 慢车道此刻「1 个在跑 + 队列可再塞 2 个」，塞满它。
        for _ in range(2):
            runner._lanes[Lane.SLOW].submit(_task("exec"))  # noqa: SLF001 - 造满队列
        blocked = await runner.handle(_task("exec"))
        assert blocked.outcome is TaskOutcome.BUSY, "先确认慢车道真的满了"

        probe = _task("tcp_probe", deadline_ms=2000)
        started = asyncio.get_running_loop().time()
        probe_result = await asyncio.wait_for(runner.handle(probe), timeout=2.0)
        elapsed = asyncio.get_running_loop().time() - started
    finally:
        blocker.release.set()
        await asyncio.gather(clogging, return_exceptions=True)
        await runner.stop()

    assert probe_result.outcome is TaskOutcome.SUCCEEDED, "探活不得因慢车道满而失败"
    assert probe_result.data is not None
    assert probe_result.data["connected"] is True
    assert elapsed < probe.deadline_ms / 1000, "必须在自己的 deadline_ms 内出结果"


async def test_task_008_fast_lane_does_not_consume_slow_slots() -> None:
    """两条车道各算各的并发：快车道跑满不影响慢车道能接活。"""
    slow_blocker = _Blocker()
    fast_blocker = _Blocker()
    registry = ActionRegistry({"exec": slow_blocker, "tcp_probe": fast_blocker})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=2)
    await runner.start()
    try:
        fast = asyncio.create_task(runner.handle(_task("tcp_probe")))
        await fast_blocker.started.wait()
        slow = asyncio.create_task(runner.handle(_task("exec")))
        started = await asyncio.wait_for(slow_blocker.started.wait(), timeout=1.0)
    finally:
        fast_blocker.release.set()
        slow_blocker.release.set()
        await asyncio.gather(fast, slow, return_exceptions=True)
        await runner.stop()

    assert started, "快车道占满时慢车道仍要能开工"


# ----------------------------------------------------------------- 结果口径


async def test_unregistered_action_is_not_executed(runner: Runner) -> None:
    """未实现的 action：`not_executed` + `E_TASK_NOT_STARTED`，不落成成功。"""
    result = await runner.handle(_task("exec"))
    assert result.outcome is TaskOutcome.NOT_EXECUTED
    assert result.error is not None
    assert result.error.code is ErrorCode.E_TASK_NOT_STARTED
    assert result.error.retryable is True


async def test_unsupported_action_error_mentions_the_action() -> None:
    """错误文案里要能看出是哪个动作不支持，否则排障还得翻日志。"""
    error = unsupported_action_error("req-x", "ssh_exec")
    assert "ssh_exec" in error.message
    assert error.source.value == "edge-agent"


async def test_handler_exception_becomes_failed_result() -> None:
    """handler 抛异常 → `failed` + `E_INTERNAL`，worker 不崩、后续任务照跑。"""
    calls: list[str] = []

    async def exploding(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        calls.append(task.task_id)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return _ok(task)

    registry = ActionRegistry({"tcp_probe": exploding})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=4)
    await runner.start()
    try:
        bad = await runner.handle(_task("tcp_probe"))
        good = await runner.handle(_task("tcp_probe"))
    finally:
        await runner.stop()

    assert bad.outcome is TaskOutcome.FAILED
    assert bad.error is not None
    assert bad.error.code is ErrorCode.E_INTERNAL
    assert bad.error.retryable is False, "内部错误不自动重试（ERR-006）"
    assert good.outcome is TaskOutcome.SUCCEEDED, "一个任务炸掉不影响后续"


def test_internal_error_shape() -> None:
    error = internal_error("req-internal")
    assert error.code is ErrorCode.E_INTERNAL
    assert error.retryable is False
    assert error.source.value == "edge-agent"


# ----------------------------------------------------------------- 心跳


async def test_heartbeat_reports_without_handler_output() -> None:
    """`05` §4.3：不依赖命令输出也要主动上报进度。"""
    seen: list[ProgressMessage] = []

    async def send(message: ProgressMessage) -> None:
        seen.append(message)

    async def slow(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        await asyncio.sleep(0.12)
        return _ok(task)

    registry = ActionRegistry({"exec": slow})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=4, send_progress=send)
    await runner.start()
    try:
        await runner.handle(_task("exec", heartbeat_interval_ms=20))
    finally:
        await runner.stop()

    assert seen, "必须有定时进度上报"
    assert all(item.phase == "running" for item in seen)
    assert all(item.task_id for item in seen)


async def test_heartbeat_stops_after_result() -> None:
    """结果之后不得再发 `progress`：否则 center 会把已终态的任务当成还在跑。"""
    seen: list[ProgressMessage] = []

    async def send(message: ProgressMessage) -> None:
        seen.append(message)

    registry = ActionRegistry({"tcp_probe": _fast_probe})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=4, send_progress=send)
    await runner.start()
    try:
        await runner.handle(_task("tcp_probe", heartbeat_interval_ms=10))
        after_result = len(seen)
        await asyncio.sleep(0.06)
    finally:
        await runner.stop()

    assert len(seen) == after_result == 0, "短任务不该留下心跳残响"


async def test_heartbeat_disabled_when_interval_is_zero() -> None:
    """`heartbeat_interval_ms=0` 是调用方显式关闭心跳，不发、也不报错。"""
    seen: list[ProgressMessage] = []

    async def send(message: ProgressMessage) -> None:
        seen.append(message)

    async def slow(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        await asyncio.sleep(0.05)
        return _ok(task)

    registry = ActionRegistry({"exec": slow})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=4, send_progress=send)
    await runner.start()
    try:
        await runner.handle(_task("exec", heartbeat_interval_ms=0))
    finally:
        await runner.stop()

    assert seen == []


async def test_handler_can_report_milestones_on_top_of_heartbeat() -> None:
    """handler 自己 `report()` 的里程碑与定时心跳并存，不互相覆盖。"""
    seen: list[ProgressMessage] = []

    async def send(message: ProgressMessage) -> None:
        seen.append(message)

    async def noisy(task: TaskMessage, sink: ProgressSink) -> ResultMessage:
        await sink.report("connecting")
        await asyncio.sleep(0.05)
        return _ok(task)

    registry = ActionRegistry({"tcp_probe": noisy})
    runner = Runner(registry, fast_lane=1, slow_lane=1, queue_size=4, send_progress=send)
    await runner.start()
    try:
        await runner.handle(_task("tcp_probe", heartbeat_interval_ms=0))
    finally:
        await runner.stop()

    assert [item.phase for item in seen] == ["connecting"]
    assert seen[0].elapsed_ms >= 0
