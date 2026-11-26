# CogLink 1.4.1 Agent 使用说明（AGENT-USAGE）

安装完成后，宿主应暴露名为 `coglink` 的 MCP server，共 **17 个工具**。

## 先做三次检查

1. `kb_status()`：本地索引是否可用、当前镜像版本、未提交数量。
2. `sync_status()`：center 最新版本、是否可下载、是否有门禁。
3. `ljb_devices()`：设备快照。快照为空不代表设备离线，最终以 `ljb_connect` 为准。

## 工具分组

- 知识库（7）：`kb_status`、`kb_search`、`kb_outline`、`kb_read`、`kb_backlinks`、
  `kb_extract`、`kb_reindex`。
- 同步（5）：`sync_status`、`sync_download`、`sync_submit`、`sync_list_submissions`、
  `sync_get_submission`。
- 远程（5）：`ljb_devices`、`ljb_connect`、`ljb_session`、`ljb_disconnect`、`ljb_call`。
- `ljb_call` 的 action 只有：`tcp_probe`、`exec`、`ssh_exec`、`http_request`、
  `crip_scan`、`crip_call`、`serial_exec`。实参名是 `args`，不是 `params`。

## 推荐日常流程

```text
sync_status -> kb_search / kb_read -> 干活 -> sync_submit
```

- 先看版本和门禁，再检索；标题命中也要 `kb_read` 读正文。
- 新知识先查重，值得沉淀才写 Markdown 并提交。
- **不要自动 `sync_submit`**；提交前说明将提交的文件和摘要，并取得用户确认。
- 远程变更前先说明目标、影响和回退方式，取得用户确认再执行。

## 硬规则

- 一台终端一个节点；不要把 `client.yaml` 复制到另一台终端。
- 永远不在聊天、报告或日志中输出 `client_token`、登记 code、admin token 或密码。
- 首次同步时工作区必须为空；有未提交改动时不要用 `sync_download` 绕过门禁。
- `sync_download`、`sync_submit`、`discard_uncommitted` 都不自动执行。
- 不把 `pending` 说成“已发布”；它只是进入审核队列。
- 不把 `exec` 当跳板访问第三台主机；目标不是被控端本机时用 `ssh_exec`。

## 常见错误

| 现象 | 下一步 |
|---|---|
| 宿主没有 `coglink` 或不足 17 工具 | 重启/重载宿主；检查 `install-result/mcp.json`，按安装文档重跑 `install-mcp` |
| `index_missing` / `empty_index` | 先 `kb_status`；需要时 `kb_reindex`，本地无镜像再看 `sync_status` |
| `E_KB_UNCOMMITTED` | 先审阅改动并 `sync_submit`；不得自行放弃或删除工作区文件 |
| `center_unreachable` | 保留本地镜像和索引，检查网络，稍后重试；不要删状态 |
| `E_SESSION_EXPIRED` / 无活跃会话 | 重新 `ljb_connect`，确认设备后再调用；不要静默切换设备 |
| `E_TASK_UNKNOWN` | 任务可能已下发：禁止自动重试；用 `ljb_session` 查状态并人工确认现场 |
| `E_INVALID_PARAMS` | 检查 action 名、`args` 结构和写操作的显式 `target`；不要原样重试 |
| 登记 code 401 / 已过期 | 向发送方索取新 code；不要在旧 code 上反复重试 |
