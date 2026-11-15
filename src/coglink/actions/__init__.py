"""edge 动作实现（P2-06 起）。

`tcp_probe` 在本包内；`exec` / `ssh_exec` / `http_request` 因带子进程与流式读取，
放在 `coglink.edge` 下。**未实现的动作不在这里挂空壳**：`ActionRegistry` 里没有它，
`Runner.handle()` 会明确回 `E_TASK_NOT_STARTED`（TASK-017）。
"""

from __future__ import annotations

from coglink.actions.tcp_probe import TCP_PROBE, tcp_probe

__all__ = ["TCP_PROBE", "tcp_probe"]
