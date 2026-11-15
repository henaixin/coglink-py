---
name: remote
description: 用 5 个 ljb_* 工具发现设备、建立会话、下发命令、查看会话并断开；说明三个时间参数、断线语义与 E_TASK_UNKNOWN 的不自动重试规则。
---

# 远端设备操作（remote）

5 个 `ljb_*` 工具经 center 的 WS 转发到 edge。**控制端只有 `client_token` 一个凭据**；
`ljb_devices` 用它在 WS `role=client` 上看 `peers` 快照，其余工具用 `conn_id` 指向会话。

## 五个工具

| 工具 | 必填 | 行为 |
|---|---|---|
| `ljb_devices` | 无 | 设备发现：不传 `device_id` 返回列表（`query` 搜索、`limit` 默认 20/上限 100）；传则只答单台「在不在」 |
| `ljb_connect` | `device_id`、`password` | 建会话；成功即返回目标机环境（`env.os/arch/shell/encoding`） |
| `ljb_call` | `action` + `args` | 下发动作；自动带当前 `conn_id`，只在确定未送达时允许重连重试一次 |
| `ljb_session` | 无 | 只读查询：不传返回全部会话，传 `conn_id` 返回单个；不联网、不改状态 |
| `ljb_disconnect` | 无 | 断开指定会话（缺省当前活跃会话），清除自动重连状态 |

本版本 `ljb_call` 只实现了 `tcp_probe`；`http_request` / `exec` / `ssh_exec` 属于契约
里存在但当前版本不支持的值，传入会明确返回 `E_TASK_NOT_STARTED`，不要围绕它们设计流程。

## 三个时间参数（只用这三个）

| 参数 | 含义 | 默认 |
|---|---|---|
| `heartbeat_interval_ms` | 进度上报间隔 | 30000 |
| `deadline_ms` | 命令绝对执行上限 | 1800000（30 分钟） |
| `stale_ttl_ms` | 无心跳多久进入判死复核 | 由 heartbeat 派生，下限 10 秒 |

**不接受 `timeout_ms`。** MCP 客户端自身的请求超时必须大于服务端 `deadline_ms`；
若客户端不支持配置超时，`ljb_call` 只用于短命令，长命令改分段执行或把 `deadline_ms`
压到 30 分钟内。客户端超时错误**不得**被当作任务失败——它不带统一错误对象，不能判断
任务是否已执行。

## 会话与断线语义

`ljb_session` 是复数：一个常驻 client 可以同时持有多个会话，不存在「当前唯一会话」。
`sessions[].state` 为 `connecting` / `ready` / `degraded` / `lost`：
`lost` 表示连接已断但用户未主动断开，客户端正在自动重连。

- **禁止静默切换。** 活跃会话进入 `lost` 时，客户端不得把活跃指针切到另一台设备。
  下一次 `ljb_call` 必须基于原会话报错（`E_SESSION_EXPIRED` / `E_SESSION_PEER_GONE`），
  由 Agent 显式重新 `ljb_connect`。
- 会话错误只有在**任务尚未下发**时才可直接重试；任务已下发后断线一律转 `E_TASK_UNKNOWN`。
- `ljb_devices` 的 `online` 是快照时刻状态，不是实时探测；`stale=true` 表示快照超过
  5 分钟。要确认此刻可达，用 `ljb_connect`。
- 凭据只以 `credential.source` 与 `persistent` 暴露；密码用完即弃，不返回、不记日志。

## `E_TASK_UNKNOWN`：不自动重试

任务已下发后的断线、服务重启或回包丢失一律返回 `E_TASK_UNKNOWN`：

- `retryable=false`，**禁止系统自动重试**，也禁止 Agent 自行重放。
- 必须让用户人工确认现场（命令可能已经执行），再决定是否重新下发。
- 只有 `not_executed`（确定没发出去）与 `busy`（背压拒绝、未执行）才允许自动重试，
  且必须有次数上限与幂等保护。

收到 `E_TASK_UNKNOWN` 时，先 `ljb_session` 看会话状态，再向用户报告「结果未知，可能已执行」，
不要把它翻译成「命令失败」。

完整流向见 `_shared/remote-flow.md`。
