# 远端流（client 口径）

本文件描述控制端操作远端设备的完整链路。所有动作都在 client 侧，经由 MCP 工具完成；
**不直接调用 center 的管理接口**，也不涉及审核/发布。

```text
ljb_devices ── 看快照（online 是快照时刻，stale 5 分钟）
     │
     └─ 选定设备 → ljb_connect(device_id, password)
                        │
                        ├─ 成功 → 拿到 conn_id + env
                        │            │
                        │            └─ ljb_call(action, args) ── 结果 ok/exit_code/stdout/stderr
                        │
                        └─ 密码错误 → 不自动重试
     │
ljb_session ── 随时只读：sessions[] / active_conn_id / state
     │
ljb_disconnect ── 断开（缺省活跃会话），清自动重连
```

## 断线与未知任务

- `state=lost` 是正常终态：连接断了但用户未主动断开，客户端在自动重连。
- **禁止静默切换**活跃会话。`lost` 时下一次 `ljb_call` 必须对原会话报
  `E_SESSION_EXPIRED` / `E_SESSION_PEER_GONE`，由 Agent 显式重新连接。
- 任务已下发后的断线、重启、回包丢失一律 `E_TASK_UNKNOWN`：`retryable=false`，
  禁止系统自动重试，必须人工确认现场。
- 只有 `not_executed` 与 `busy` 允许自动重试；`failed` 默认不自动重试。
- 三个时间参数：`heartbeat_interval_ms`（默认 30000）、`deadline_ms`（默认 1800000）、
  `stale_ttl_ms`（由 heartbeat 派生，下限 10 秒）；没有 `timeout_ms`。
- 客户端 MCP 请求超时必须大于 `deadline_ms`；客户端超时不是任务失败。
