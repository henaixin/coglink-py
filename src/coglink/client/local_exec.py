"""本机会话的执行内核（P10-04a）。

本机会话没有 WS 连接、没有握手、没有密码：`ljb_call` 直接派发给**本进程内**的
edge handler。因此这里刻意不复用 `Runner`——Runner 的价值是双车道、有界队列与
背压，那是「跨网络把任务交给远端」才需要的；本机调用多一层排队，只会让
「本机也要等」变成新的故障点。

三条边界：

1. **零帧。** 进度出口是一个丢弃用的协程，handler 上报进度不会发到任何地方。
2. **原样返回。** handler 的 `ResultMessage` 一律不改写，本机与远端的结果帧语义
   必须一致，否则上层要按「是不是本机」分支处理结果。
3. **未注册动作不抛异常。** 回 `E_TASK_NOT_STARTED`，与 `Runner.handle()` 同码同义
   （参数没问题，是本版本没实现这个动作）。
"""

from __future__ import annotations

from typing import Final

from coglink.common.ids import new_conn_id, new_request_id, new_task_id
from coglink.edge.runner import (
    ActionHandler,
    ActionRegistry,
    ProgressSink,
    unsupported_action_error,
)
from coglink.protocol.ws import ProgressMessage, ResultMessage, TaskMessage, TaskOutcome

#: 本机设备的固定标识。设备表里不存在第二台「本机」，所以它是个常量而非配置。
LOCAL_DEVICE_ID: Final = "local"

#: 本机执行没有网络往返，但 handler 仍可能跑长命令，给足 30 分钟。
LOCAL_DEADLINE_MS: Final = 1_800_000
#: 本机结果不经过 center 的中继队列，stale 只用于统一帧结构。
LOCAL_STALE_TTL_MS: Final = 60_000


def is_local(device_id: str) -> bool:
    """大小写不敏感：`"local"` / `"LOCAL"` 都算本机。"""
    return device_id.strip().lower() == LOCAL_DEVICE_ID


async def _discard(message: ProgressMessage) -> None:
    """本机没有对端可发：进度一律丢弃（不是缓存，不做补传）。"""
    return None


def _handler_for(
    registry: ActionRegistry | dict[str, ActionHandler], action: str
) -> ActionHandler | None:
    """两种注册表都能查：`ActionRegistry` 与测试里的普通 dict。"""
    return registry.get(action)


async def run_local(
    action: str,
    params: dict[str, object],
    *,
    registry: ActionRegistry | dict[str, ActionHandler] | None = None,
) -> ResultMessage:
    """在本进程内执行一个 action，返回结果帧（**从不抛异常**）。

    `registry` 非空时用它（单测注入假 handler），否则取 edge 侧的真实注册表。
    """
    if registry is None:
        # 延迟导入：`edge.__main__` 是入口模块，client 不该在导入期把它拖进来。
        from coglink.edge.__main__ import build_registry

        registry = build_registry()

    task = TaskMessage(
        request_id=new_request_id(),
        task_id=new_task_id(),
        conn_id=new_conn_id(),
        action=action,
        params=params,
        heartbeat_interval_ms=0,
        deadline_ms=LOCAL_DEADLINE_MS,
        stale_ttl_ms=LOCAL_STALE_TTL_MS,
    )
    handler = _handler_for(registry, action)
    if handler is None:
        return ResultMessage(
            request_id=task.request_id,
            task_id=task.task_id,
            outcome=TaskOutcome.FAILED,
            error=unsupported_action_error(task.request_id, action),
        )

    sink = ProgressSink(task_id=task.task_id, send=_discard)
    return await handler(task, sink)
