# CogLink 用户快速上手：Skill 与 MCP

适用版本：**1.4.2 起**。**读者：最终用户**，不要求你会安装或签发令牌；安装文档
[agent-client-install.md](agent-client-install.md) 是给 Agent 看的，不是给你手装的。

## 0. 拿到包后：先把安装交给 Agent

你不需要自己解压、写 code、改 MCP 配置。把下面这些文件放在同一目录，
整包发给你的 Agent：

```text
CogLink-Client-MCP-1.4.2-<platform>.zip
CogLink-Client-Skill-1.4.2.zip
agent-client-install.md
```

当前默认不使用 kit 校验；发送方只需在消息里给出 site、center_id、version。
KIT-INFO/KIT-SHA256SUMS 是可选的防错层，见 [agent-kit.md](agent-kit.md)。

一次性登记 code **不要**放进这个包或群聊，单独安全发给 Agent；
一个终端一个 code。

可以直接对 Agent 说：

> 请按 `agent-client-install.md` 安装这两个包。安装完成后回报：
> `node_id`、doctor 结果（必须是 17 tools）、MCP 写入目标和 Skill 安装路径。
> 不要输出登记 code、client_token、admin token 或密码。

Agent 安装并验收完成后，你再从下面的第 1 节开始使用。如果 Agent 说没有权限
修改 MCP 配置或重启宿主，找管理员处理，不要自己猜路径。

## 1. 先理解四个角色

```text
你
└─ Agent（WorkBuddy / Cursor / Claude 等）
   └─ Skill：告诉 Agent“怎么做这类事”
      └─ MCP：17 个真正可调用的工具
         └─ center：身份、知识库、任务中枢
            └─ edge：设备侧执行器
               └─ 现场设备
```

| 角色 | 你可以把它理解成 | 负责什么 |
|---|---|---|
| **Skill** | 工作流和领域说明 | 先查知识库、先确认设备、远程操作前后要做什么 |
| **MCP** | Agent 的工具箱 | `kb_*`、`sync_*`、`ljb_*` 共 17 个工具 |
| **center** | 中枢 | 客户端身份、知识库版本、设备连接、任务记录 |
| **edge** | 设备代理 | 在目标设备上执行 SSH、命令、HTTP、串口、CRIP 等动作 |

关键点：

- **Skill 不直接执行动作**；它指导 Agent 选择流程。
- **MCP 才是实际调用**；Agent 通过 MCP 工具访问 center/edge。
- 没有 Skill 也能直接用 MCP；装了 Skill，Agent 更知道先做什么、什么不能自动做。
- `coglink` 是总入口；需要 CRIP 时会按需加载 `crip`。

## 2. 第一次使用：让 Agent 做三次检查

对 Agent 说：

> 先做一次 CogLink 自检：看知识库状态、同步状态和设备列表。

对应工具：

1. `kb_status()`：本地索引、镜像版本、未提交数量
2. `sync_status()`：center 最新版本、是否可下载、是否有门禁
3. `ljb_devices()`：设备快照

`ljb_devices` 为空或显示旧快照，不代表设备一定离线；最终以 `ljb_connect` 结果为准。

## 3. Skill 怎么选

| Skill | 适合你说的话 | 主要行为 |
|---|---|---|
| `coglink` | “用 CogLink 帮我看一下……” | 总调度，按需加载其它 Skill |
| `ask` | “在知识库里找……”“解释这篇文档……” | 检索、阅读、引用知识库 |
| `remote` | “看有哪些设备”“连到设备执行……” | 设备发现、连接、远程动作 |
| `crip` | “用 CRIP 扫一下……”“调 CRIP 接口……” | CRIP 扫描/接口调用 |
| `sync-data` | “同步最新知识”“把这份整理提交” | 下载、提交、审核状态 |

你不需要记工具名；用自然语言说目标即可。Agent 会根据 Skill 选择工具。

## 4. MCP 的 17 个工具

### 知识库（7）

`kb_status`、`kb_search`、`kb_outline`、`kb_read`、`kb_backlinks`、
`kb_extract`、`kb_reindex`

适合：

- “知识库里有没有关于 X 的资料？”
- “读一下某篇文档，按章节总结。”
- “这篇文档被哪些文档引用？”
- “把这份 PDF/Word 提取成 Markdown。”

### 同步（5）

`sync_status`、`sync_download`、`sync_submit`、`sync_list_submissions`、
`sync_get_submission`

适合：

- “同步一下最新知识。”
- “我本地改了几篇，提交到知识库。”
- “我之前提交的审核到哪一步了？”

### 远程（5）

`ljb_devices`、`ljb_connect`、`ljb_session`、`ljb_disconnect`、`ljb_call`

`ljb_call` 支持的 action：

```text
tcp_probe  exec  ssh_exec  http_request  crip_scan  crip_call  serial_exec
```

> 工具参数是 `args`，不是 `params`。这是 Agent 调用时最容易写错的地方。

## 5. 最常见的五件事

### 查资料

> “在知识库找 CogLink 的部署说明，先给结论，再给原文位置。”

Agent：`sync_status` → `kb_search` → `kb_read`。

### 看现场设备

> “现在有哪些 edge 设备在线？列一下名称和状态。”

Agent：`ljb_devices`；需要确认时再 `ljb_connect`。

### 远程执行

> “连到 3 号设备，检查磁盘占用；只读，不要改配置。”

Agent：`ljb_connect` → `ljb_call(action="exec", args={...})` → `ljb_disconnect`。

涉及重启、写文件、改配置、执行命令前，Agent 必须先说明目标、影响和回退方式，
得到你确认后再执行。

### 同步知识

> “把最新知识同步下来，先告诉我版本和会改哪些文件。”

Agent：`sync_status` → `sync_download`。

首次同步时本地工作区必须为空；有未提交改动时不要绕过门禁。

### 提交知识

> “把这份总结写成 Markdown，先给我看，再提交。”

Agent：写文件 → 给你看 → `sync_submit`。

`pending` 只表示进入审核队列，**不是已发布**。

## 6. 必须知道的硬规则

- **一台终端一个节点**；不要把 `client.yaml` 复制给另一台终端。
- 不在聊天、报告、日志里输出 `client_token`、登记 code、admin token、密码。
- 远程写操作必须先说明目标、影响、回退方式，并等待确认。
- `sync_submit`、`sync_download`、`discard_uncommitted` 不由 Agent 自动执行。
- 不把 `pending` 说成“已发布”。
- 不把 `exec` 当跳板访问第三台主机；目标不是被控端本机时用 `ssh_exec`。
- 不同 center 的包不能混用；`center_id` 不一致就停止。

## 7. 常见问题

| 现象 | 你该怎么做 |
|---|---|
| 宿主里没有 `coglink` 或不足 17 个工具 | 让安装 Agent 按 [agent-client-install.md](agent-client-install.md) 检查/重启宿主 |
| `index_missing` / 知识库搜不到 | 先让 Agent 跑 `kb_status`；必要时 `kb_reindex`，再 `sync_status` |
| `E_KB_UNCOMMITTED` | 先审阅本地改动并提交；不要自行删除或放弃 |
| `center_unreachable` | 保留本地镜像和索引，检查网络，稍后重试 |
| `E_SESSION_EXPIRED` / 没有活跃会话 | 让 Agent 重新 `ljb_connect`，确认设备后再调用 |
| `E_TASK_UNKNOWN` | 任务可能已下发；不要自动重试，先 `ljb_session` 查状态并确认现场 |
| `E_INVALID_PARAMS` | 检查 action 名、`args` 结构、写操作是否给了明确 target；不要原样重试 |
| `sync_status` 报 401 / 控制端凭据无效 | center 有多个 client 且本机 client 低于 1.4.2：升级 client，或让管理员临时打开 `knowledge.compat_client_scan` |
| 管理页看不到客户端/在线状态 | 用 1.4.2+ 的管理页 `/admin/clients`；旧“分发状态”页不含在线字段 |

## 8. 安装、签发和深入使用

- Agent 自安装：[agent-client-install.md](agent-client-install.md)
- 登记码签发与使用：[client-登记码-使用教程.md](client-登记码-使用教程.md)
- 发送方生成 kit：[agent-kit.md](agent-kit.md)

你只需要记住一句话：

> **Skill 负责“怎么做”，MCP 负责“真正做”，center/edge 负责“在哪里做”。**
