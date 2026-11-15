---
name: coglink
description: CogLink 总入口：调度 ask（本地知识库检索）、remote（远端设备操作）、sync-data（中心版本同步）三个 Skill，并给出安装后的逐项验证流程。
---

# CogLink 控制端入口

本 Skill 是控制端的唯一入口。它不直接实现能力，而是判断当前请求属于哪条能力流，
再把工作交给对应的 Skill。三条能力流互不混用：

| 请求 | 交给 | 连接边界 |
|---|---|---|
| 查知识库、读笔记、找反链 | `ask` | 纯本地，`kb_*` 全程不联网 |
| 连设备、下发命令、看会话 | `remote` | 经 center 的 WS 转发，`ljb_*` |
| 看版本、提交改动、拉取新版本 | `sync-data` | center 的 `/api/v1/kb/*`，`sync_*` |

## 调度规则

1. **先判意图，再选 Skill。** 用户问「有没有这篇笔记」走 `ask`；问「这台机器通不通」
   走 `remote`；问「中心有没有新版本 / 把改动交上去」走 `sync-data`。
2. **一个请求只走一条流。** 不要为了「顺便更新」在 `kb_*` 之后自动拉取；检索不命中
   时只按 `ask` 的引导调用 `sync_status`，由用户或上层显式决定下一步。
3. **入口不替用户做危险决定。** 不断线重连未知任务、不自动提交、不放弃用户的本地改动。
4. 需要细节时读对应的子 Skill；三个 flow 文档放在 `_shared/`，是三条流的共同口径。

## 验证流程

安装完成后按顺序做下面五步。全部通过才说明「包能装、工具能看到、三条流各自可用」。
每步都给出期望结果与失败处置；不要跳步，也不要只看进程是否启动。

### 第 1 步：`doctor`

运行：

```sh
coglink-client doctor
```

期望：退出码 0，输出 `status: ok`（JSON 模式为 `{"status": "ok", ...}`）；配置路径、
凭据来源与 center 地址都能读到。

失败处置：

- 提示配置文件不存在：先按安装回执里的 `config` 路径创建/编辑 `client.yaml`。
- 提示 center 不可达：核对 `center.api_url`、`tls_verify` 与出站 443 端口；本地检索不受影响，
  可先用 `ask` 继续工作。
- 提示目录不可写：用 `--prefix` 重装到可写目录，或修正目录权限后重跑安装器。

### 第 2 步：17 个工具可见

在 MCP 客户端里列出 CogLink 提供的工具，期望**恰好 17 个**，且名称与下面一致：

- 指令组 5 个：`ljb_call`、`ljb_connect`、`ljb_disconnect`、`ljb_session`、`ljb_devices`
- 检索组 7 个：`kb_search`、`kb_outline`、`kb_read`、`kb_backlinks`、`kb_status`、
  `kb_extract`、`kb_reindex`
- 同步组 5 个：`sync_status`、`sync_submit`、`sync_download`、`sync_list_submissions`、
  `sync_get_submission`

失败处置：

- 一个都看不到：MCP 条目没生效。检查安装回执的 `mcp` 字段与客户端配置里的 `coglink` 条目，
  确认 `command` 是绝对路径，然后重启客户端。
- 只看到一部分：客户端把工具藏在脚本沙箱里（codemode）。Pi Agent 需要 `exposure=direct`；
  其他客户端确认没有启用工具过滤。
- 数量不是 17：先确认连的是本版本的 `coglink-client`，再重跑安装器覆盖旧条目。

### 第 3 步：一次 `kb_search`

调用：

```text
kb_search(query="任意一个本地存在的词")
```

期望：成功返回 `{keys, rows}`；即使零命中也不是错误，而是在
`structuredContent.miss.next` 里给出 `["sync_status"]`。

失败处置：

- `reason=index_missing`：调用 `kb_reindex` 重建本地索引，不要重装整个包。
- `reason=empty_index`：确认工作区或受管镜像里确实有 Markdown 文件。
- 工具报错：检查 `knowledge.state_dir` 是否可写、索引文件是否损坏。
- 零命中：不要直接 `sync_download`，先按第 4 步看 `sync_status`。

### 第 4 步：一次 `sync_status`

调用：

```text
sync_status()
```

期望：返回 `local_version`、`applied_version`、`center_latest`、`update_available`、
`uncommitted`、`can_download`、`blocked_reason`、`last_sync`、`pending_report`。
`blocked_reason` 只会是 `null` / `uncommitted_changes` / `already_latest` / `center_unreachable`。

失败处置：

- `center_unreachable`：这是降级结果，不是工具失败；本地检索继续可用，稍后重试。
- `uncommitted_changes`：按 `sync-data` 的流程先 `sync_submit`，成功后再 `sync_download`。
- `already_latest`：无需下载；检索不到就是本地确实没有。
- 工具直接报错：核对 `client_token` 与 center 的 `/api/v1/kb/*` 认证配置。

### 第 5 步：一次 `ljb_devices`

调用：

```text
ljb_devices()
```

期望：返回 `{devices, total, truncated, fetched_at}`。设备列表可以为空，但必须有
`fetched_at`；`stale=true` 表示快照超过 5 分钟，`online` 只是快照时刻的状态。

失败处置：

- 没有任何快照（`stale=true` 且从未取到）：确认 client 已用 `client_token` 注册 WS
  `role=client`，稍后重试。
- 列表为空：去 center 管理页面确认设备已登记并在线，不要在客户端猜设备存在。
- 需要确认某台此刻可达：不要依赖 `online`，用 `ljb_connect` 建会话验证。
- 返回 `E_AUTH_*`：`client_token` 无效或已吊销，按安装说明重新初始化凭据。

五步都通过后，再按用户的实际请求进入 `ask` / `remote` / `sync-data`。
