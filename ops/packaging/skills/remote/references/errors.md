# Remote 结果解读与错误处理

> 工具与 action 参数见 [`actions.md`](actions.md)；入口与硬边界见 [`../SKILL.md`](../SKILL.md)。

## 结果解读

成功形如 `{"task_id": "task-…", "outcome": "succeeded", "data": {…}}`；
失败时返回 `isError=true`，文本是统一错误对象（含 `code`/`retryable`/`hint`/`details`）。

| 现象 | 含义 | 处理 |
|---|---|---|
| `succeeded` + `exit_code≠0` | 命令跑了但失败 | 看 `stderr`，改命令 |
| `data.timed_out=true` / `outcome=failed` | 超时被打断 / 明确失败 | 调大 `timeout_ms` 或拆步；看 `details` 与 `stderr` |
| `outcome=busy` / `E_TASK_NOT_STARTED` | 未执行（队列满 / 没下发） | 退避后重试一次 |
| `E_TASK_UNKNOWN` | 已下发但没结果 | **禁止自动重试**，人工确认现场 |

## `E_TASK_UNKNOWN`：不自动重试

任务已下发后出现断线、center 重启、回包丢失，一律 `E_TASK_UNKNOWN`：`retryable=false`，
**系统不自动重试，Agent 也不得自行重放**。先 `ljb_session` 看状态，再告诉用户"结果未知，
命令可能已经执行"。涉及 `rm`、`reboot`、改配置、停服务时，先确认现场再决定是否重发。
只有 `E_TASK_NOT_STARTED`（确定没发出去）与 `E_BUSY`（未执行）才允许重试，且要有上限。

## 完整错误表

| 错误码 | 原因 | 动作 |
|---|---|---|
| `E_INVALID_PARAMS` | action 名不在七项内，或 `args` 形状/范围不对 | 按 `hint` 改 |
| `E_TASK_NOT_STARTED` | 无活跃会话、控制端连接已断、edge 不支持该 action | 重新 `ljb_connect`；确认 edge 版本 |
| `E_SESSION_EXPIRED` / `E_SESSION_PEER_GONE` | 会话失效 / 对端或控制端连接已断 | 重新 `ljb_connect`，别复用旧 `conn_id` |
| `E_SESSION_FOREIGN` | `conn_id` 不属于当前客户端 | 用 `ljb_session` 看真实列表 |
| `E_DEVICE_NOT_FOUND` / `E_DEVICE_OFFLINE` / `E_DEVICE_EVICTED` | 没登记 / 不在线 / 被停用 | 核对设备码；让对方查进程；被停用需管理员恢复 |
| `E_TASK_FAILED` | 命令失败、超时被杀、ssh 起不来、HTTP 失败 | 官方 Windows edge 包已内置 PuTTY（默认 `plink`）。SSH 失败先看 `details.engine` / `details.reason` / `details.failure_kind`，再对照下文「Windows plink 失败判定」；Linux 密码认证先看 `sshpass` 相关 `reason`。其他动作看 `timed_out` / `reachable` / `error_type` |
| `E_BUSY` / `E_TTL_EXCEED` | 队列满未执行 / `deadline_ms` 超上限 | 退避重试一次 / 压到 30 分钟内 |
| `E_PROTOCOL_VERSION` / `E_AUTH_UNAUTHORIZED` | 协议不一致 / 凭据无效 | 升级到同一交付版本；按安装说明重配凭据 |
| `E_UNAVAILABLE` | 等应答超时 / 服务暂时不可用 | 稍后重试；不要当"设备坏了" |
| `E_INTERNAL` / `E_CONFLICT` | 内部异常 / 会话状态冲突 | 记 `request_id` 上报；重新建会话，别原地重试 |

## Windows plink 失败判定

Windows 默认引擎是包内 `putty\plink.exe`。plink 的本地错误通常也返回 1，**不能只看 `exit_code`**，
要结合 `details.failure_kind` 与 stderr 原文：

| stderr 文本 | 判定 | 下一步 |
|---|---|---|
| `Access denied` | `auth_failed` | 口令/私钥/账号不对，或服务端禁止该认证方式；plink 私钥只认 PPK，看 `details.ppk.converted` |
| `Cannot confirm a host key in batch mode` / `Host key is not cached` | `handshake_failed` | 首连两段式会先取指纹并自动重试一次；仍失败看 `details.hostkey_retry`、`details.known_hosts`，并确认指纹是否真的变了 |
| `Unable to open connection` / `Network error` / `Connection refused` / `Host does not exist` | `remote_failed` | 先用 `tcp_probe` 确认端口；再查 DNS、防火墙、对端 SSH 服务 |
| 远端命令自身的非零退出 | 原样透传 | `exit_code` 与远端 stdout/stderr 就是答案，不是 plink 故障 |

`details.reason` 的补充取值：

| `reason` | 含义 | 下一步 |
|---|---|---|
| `plink_missing` | Windows 上 plink 与系统 `ssh` 都不可用 | 检查包内 `putty\` 是否完整、`where ssh`；可用 `COGLINK_PLINK_BIN` 指回包内可执行文件 |
| `puttygen_missing` | 需要转换私钥为 PPK，但找不到 `puttygen.exe` | 恢复包内 `putty\puttygen.exe`，或用 `COGLINK_PUTTYGEN_BIN` 指定 |
| `ppk_failed` | 私钥转 PPK 失败 | 确认私钥可读、格式受支持；必要时手工转换 |
| `connect_probe_failed` | plink 前置 TCP 预探测失败 | 先确认网络与端口；确需绕过时设 `COGLINK_SSH_CONNECT_PROBE=off` 后重启 edge |

`details.engine_fallback=plink_missing` / `plink_unusable` 表示本次实际用的是系统 OpenSSH，排障时
不要拿 plink 的错误表去套；先看 `details.engine` 落到哪个引擎。
