# CogLink 错误处理

> 流程与调用顺序见 [`flow.md`](flow.md)；入口与禁止事项见 [`../SKILL.md`](../SKILL.md)。

## 分步故障速查

### 第 1 步：查库

- `E_INVALID_PARAMS`：按 `hint` 调整 `query` 长度或 `limit`（1~50），不要原样重试。
- `E_KB_INDEX_CORRUPT`：索引损坏，进入第 2 步调用 `kb_reindex`。
- `index_missing` / `empty_index`：**不能当成零命中结论**；先建索引或拉取镜像再重试。

### 第 2 步：对齐版本

| 现象 | 动作 |
|---|---|
| `E_KB_UNCOMMITTED`（`sync_download` 门禁） | 本地有未提交增量：先 `sync_submit`，或由用户决定放弃；不得静默丢弃 |
| `E_KB_SYNC_UNAVAILABLE` / `E_KB_SYNC_TIMEOUT` | center 不可达或超时；本地检索继续可用，说明情况并让用户决定是否进入第 3 步 |
| `E_KB_VERSION_NOT_FOUND` | 目标版本不存在；看 `details.available`，不要原样重试 |
| `E_INVALID_PATH`（重建索引） | workspace 目录不存在；修配置或向用户确认路径 |
| `E_KB_INDEX_CORRUPT` | 重建索引；仍失败则检查 `index.db` 与磁盘空间 |
| `blocked_reason=center_unreachable` | 无法判断是否最新；**不得断言“没有这份知识”** |

### 第 3 步：远程控制

| 现象 | 动作 |
|---|---|
| `E_DEVICE_NOT_FOUND` | 快照里没有，不代表设备不存在；核对设备码，以 `ljb_connect` 为准 |
| `E_DEVICE_OFFLINE` | 让对方确认 edge 进程与网络；不要反复重连 |
| `E_SESSION_EXPIRED` / `E_SESSION_PEER_GONE` | 会话失效；重新 `ljb_connect`，不要静默切换到别的设备 |
| `E_TASK_NOT_STARTED` | 确定任务未执行；重连后可重试一次 |
| `E_TASK_UNKNOWN` | 已下发但没拿到结果；**禁止自动重试**，人工确认现场 |
| `E_TASK_FAILED` | 看 `details` 与 `stderr`，改命令后再说 |
| `E_BUSY` / `E_TTL_EXCEED` | 队列满则退避重试一次；超时上限则压到 30 分钟内 |
| `E_INVALID_PARAMS` | 检查 action 名与 `args` 形状；不要猜参数 |

### 第 4 步：沉淀提交

| 现象 | 动作 |
|---|---|
| `E_KB_PATH_MISSING` | 路径不存在；核对 `workspace/` 下的真实路径 |
| `E_KB_HASH_MISMATCH` | 内容与基线不一致；重新读取文件后再提交 |
| `E_KB_BASE_VERSION_CONFLICT` / `E_KB_REVISION_CONFLICT` | 基线版本已变；重新 `sync_status` 后基于最新版本重提 |
| `E_KB_SUBMISSION_STATE` | 提交状态不允许该操作；用 `sync_get_submission` 查状态 |
| `E_INVALID_PARAMS` | 检查 `changes` 元素字段与 `action` 取值 |

## 完整错误表

| 错误码 | 原因 | 动作 |
|---|---|---|
| `E_INVALID_PARAMS` | 参数形状、范围或 action 名不合法 | 按 `hint` 改参数，不要原样重试 |
| `E_INVALID_PATH` | 路径不存在，常见于 workspace 缺失 | 修配置或确认路径；不要自建空目录 |
| `E_KB_INDEX_CORRUPT` | 本地索引损坏 | `kb_reindex` 重建；仍失败检查磁盘与 `index.db` |
| `E_KB_UNCOMMITTED` | 本地有未提交增量 | 先 `sync_submit`，或由用户决定放弃 |
| `E_KB_SYNC_UNAVAILABLE` / `E_KB_SYNC_TIMEOUT` | center 不可达或同步超时 | 本地继续可用；说明情况，稍后重试 |
| `E_KB_VERSION_NOT_FOUND` | 目标版本不存在 | 看 `details.available`，不要重复请求同一版本 |
| `E_KB_PATH_MISSING` | 提交里的路径不存在 | 核对 `workspace/` 下真实路径 |
| `E_KB_HASH_MISMATCH` | 内容与基线哈希不一致 | 重新读取文件后重提 |
| `E_KB_BASE_VERSION_CONFLICT` / `E_KB_REVISION_CONFLICT` | 基底版本已变或修订冲突 | 重新 `sync_status`，基于最新版本重提 |
| `E_KB_SUBMISSION_STATE` | 提交状态不允许该操作 | 用 `sync_get_submission` 查状态 |
| `E_DEVICE_NOT_FOUND` | 快照里没有该设备 | 核对设备码；以 `ljb_connect` 的实际结果为准 |
| `E_DEVICE_OFFLINE` | 设备不在线 | 让对方查 edge 进程与网络，不要反复重连 |
| `E_SESSION_EXPIRED` / `E_SESSION_PEER_GONE` | 会话失效或对端已断开 | 重新 `ljb_connect`，不自动切换设备 |
| `E_TASK_NOT_STARTED` | 任务未开始 | 确定未执行，可重连后重试一次 |
| `E_TASK_UNKNOWN` | 已下发但结果未知 | **禁止自动重试**，人工确认现场 |
| `E_TASK_FAILED` | 动作明确失败或超时终止 | 看 `details` 与 `stderr`，改命令 |
| `E_BUSY` | 队列满，未执行 | 退避后重试一次 |
| `E_TTL_EXCEED` | `deadline_ms` 超上限 | 压缩到 30 分钟内 |
| `E_AUTH_UNAUTHORIZED` / `E_AUTH_FORBIDDEN` | 凭据无效或越权 | 重配凭据；不要绕过鉴权 |
| `E_UNAVAILABLE` | 等应答超时或 HTTP 5xx | 稍后重试，不要判定“设备坏了” |
| `E_EXTRACT_FAILED` / `E_EXTRACT_UNSUPPORTED` | 文档解析失败 / 格式不支持 | 换格式或要原件，不要循环重试坏文件 |
