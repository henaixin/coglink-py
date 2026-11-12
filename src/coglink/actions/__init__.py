"""edge 动作实现（P2-06 起）。

目前只有 `tcp_probe` 一条。**未实现的动作不在这里挂空壳**：`ActionRegistry` 里没有它，
`Runner.handle()` 会明确回 `E_TASK_NOT_STARTED`（TASK-017）。`exec` / `ssh_exec` /
`http_request` 的实现属 P5-01，本轮不开占位入口。
"""

from __future__ import annotations

from coglink.actions.tcp_probe import TCP_PROBE, tcp_probe

__all__ = ["TCP_PROBE", "tcp_probe"]
