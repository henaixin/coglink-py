---
name: coglink
description: CogLink 控制端唯一可跨域编排的 Skill，强制「先查库 → 对齐知识库版本 → 才允许远程或本地控制 → 判断是否沉淀」四步流程；任何一步没有走完，不得进入下一步。当用户没有明说 /ask、/remote、/sync-data，或一个请求同时牵涉查库、远程排查与沉淀同步时使用。
---

# CogLink 总编排：强制四步流程

这是**产品行为要求**，不是建议。控制端只有一个 MCP server（名 `coglink`），共 **17 个工具**，
只有本 Skill 可以跨 `kb_*`、`ljb_*`、`sync_*` 三个前缀调度。`ask` / `remote` / `sync-data`
各自只允许自己那一组前缀，互不替代。

四步顺序固定：**先查库、查不到先对齐版本、之后才允许控制设备、最后判断是否沉淀**。
跳步、倒序、边排查边提交，都算流程违规。

## 四步流程图

```text
                          用户请求
                             │
                             ▼
              ┌──────────────────────────────┐
              │ 第 1 步  先查库 kb_search     │
              │ 至少一次，任何任务都不例外    │
              └──────────────┬───────────────┘
                             │
              ┌──────────────┴───────────────┐
              │ 命中                         │ 零命中
              ▼                              ▼
   ┌──────────────────────┐      ┌──────────────────────────────┐
   │ kb_read / kb_outline │      │ 第 2 步  仅零命中才对齐版本   │
   │ 基于已有经验回答/执行│      │ kb_status + sync_status      │
   └──────────┬───────────┘      │ 本地落后 → sync_download     │
              │                  │ （内部重建索引）→ 重试一次   │
              │                  └──────────────┬───────────────┘
              │                                 │
              │                    ┌────────────┴────────────┐
              │                    │ 重试命中                │ 仍零命中
              │                    ▼                         ▼
              │              回到读全文          明确告知「知识库无此内容」
              │                                             │ 是否继续由用户决定
              │                                             ▼
              │                              ┌──────────────────────────────┐
              │                              │ 第 3 步  远程 / 本地控制      │
              │                              │ ljb_devices → ljb_connect    │
              │                              │ → ljb_call(args=...)         │
              │                              │ → ljb_disconnect             │
              │                              └──────────────┬───────────────┘
              │                                             │
              └──────────────────┬──────────────────────────┘
                                 ▼
                    ┌──────────────────────────┐
                    │ 第 4 步  判断是否沉淀     │
                    └────────────┬─────────────┘
                        ┌────────┴─────────┐
                        │ 值得              │ 不值得
                        ▼                   ▼
              workspace 写 Markdown   一句话说明原因
              → sync_submit                 │
                        └────────┬───────────┘
                                 ▼
                                结束
```

## 17 个工具（名称与数量是冻结点）

`kb_` 7 个：`kb_search` `kb_outline` `kb_read` `kb_backlinks` `kb_status` `kb_extract` `kb_reindex`；
`ljb_` 5 个：`ljb_devices` `ljb_connect` `ljb_call` `ljb_session` `ljb_disconnect`；
`sync_` 5 个：`sync_status` `sync_submit` `sync_download` `sync_list_submissions` `sync_get_submission`。
三组分别负责本地知识库、远端设备会话与动作、与 center 的版本同步。

工具名、参数名不得改写。尤其 `ljb_call` 的实参名是 **`args`**，不是 `params`。

> 工具名、action 与跨域边界的唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

## 第 1 步：先查库（强制）
**目的**：在动手之前，先确认知识库里是否已有答案、流程或同类故障记录，避免重复劳动和凭空猜测。

**调用**：任何任务开始前，先调用至少一次：

```text
kb_search(query="用户问题里的关键词", limit=10)
```

查询词优先用：设备码、错误码、产品型号、现象短语。多个词是 AND，词太多会过窄。
命中后按需读全文：

```text
kb_outline()                       → 先看目录与来源分组
kb_read(path="命中的路径")          → 读原文
kb_read(path="...", offset=200, max_lines=200)  → 长文分页
kb_backlinks(name="笔记名")         → 看反链与上下文
```

**判据**：

| 结果 | 判定 | 下一步 |
|---|---|---|
| `rows` 非空 | 命中 | 用 `kb_read` / `kb_outline` 读全文，基于已有经验回答或执行 |
| `rows` 为空且 `miss.reason=no_local_match` | 库里有文档但没匹配 | 进入第 2 步对齐版本 |
| `rows` 为空且 `miss.reason=index_missing` / `empty_index` | 索引缺失或为空，不等于“没有知识” | 进入第 2 步，先 `kb_reindex` |
| 工具返回错误 | 调用失败 | 按错误码处理，不要直接连设备 |

**失败怎么办**：

- `E_INVALID_PARAMS`：按 `hint` 调整 `query` 长度或 `limit`（1~50），不要原样重试。
- `E_KB_INDEX_CORRUPT`：索引损坏，进入第 2 步调用 `kb_reindex`。
- `index_missing` / `empty_index`：**不能当成零命中结论**；先建索引或拉取镜像再重试。

## 第 2 步：查不到 → 对齐知识库版本

**目的**：确认“查不到”是因为本地知识库过期、没有镜像，还是中心端确实没有这份内容。

**调用**：

```text
kb_status()      → local_version（本地受管镜像版本，无镜像时为 null）
                 → mirror.version、index.ready、workspace.path
sync_status()    → center_latest（中心端最新版本）
                 → update_available、can_download、blocked_reason
```

`kb_status` 纯本地、不联网，拿不到中心端版本；中心端最新版本以 `sync_status` 的
`center_latest` 为准（工具面没有单独叫 `latest_version` 的字段，按同义处理）。

**判据与动作**：

1. `local_version=null` 或本地没有镜像 → 视为本地落后，执行 `sync_download()`。
2. 本地与中心都能取到版本 → 按 `V<major>.<minor>` **逐段数值比较**，例如 `V1.10 > V1.9`，
   不要按字符串排序。
3. 本地 < 中心 → 执行：

   ```text
   sync_download()          → 拉取最新受管镜像（有镜像走增量，没有走全量）
   kb_search(query="与第 1 步完全相同的 query")
   ```

   `sync_download` 成功后会由客户端内部重建索引，无需再手动重建；直接重试同一 query 即可。

4. 同一 query 重试一次：
   - 命中 → 回到第 1 步的读全文分支，按已有经验回答或执行。
   - 仍零命中 → 明确告知用户“**知识库无此内容**”，再询问是否继续进入第 3 步。
     是否继续由用户决定，不能自作主张。
5. 本地已是最新（`blocked_reason=already_latest`）→ 直接给出“知识库无此内容”的结论，
   再询问是否继续。

**拉取前必须先处理本地增量（重要）**：

`sync_download` **不会**把本地改动推送到中心端，也不会替你合并。它是一道门禁：

```text
本地 workspace 有未提交改动
  → sync_download 直接失败，返回 E_KB_UNCOMMITTED
  → details 里给出 added / modified / deleted 的文件清单与 count
```

遇到 `E_KB_UNCOMMITTED` 只有两条合法出路，**必须让用户选**：

| 选择 | 调用 | 说明 |
|---|---|---|
| 先推送再拉取 | `sync_submit(summary=...)` 成功后重试 `sync_download` | 本地改动进入提交队列，由中心端审核；**推荐** |
| 显式丢弃再拉取 | `sync_download(discard_uncommitted=true, discard_reason="...")` | 丢弃不可恢复，`discard_reason` 必填 1~200 字；**必须用户明确同意** |

禁止事项：
- 不要为了"让下载通过"而擅自 `discard_uncommitted=true`——那是删用户的数据
- 不要在失败后反复重试 `sync_download`，它不会自己变通过
- 不要把"本地有改动"当成"版本落后"，两者是不同状态：前者是 workspace 脏，后者是镜像旧

**失败怎么办**：

| 现象 | 动作 |
|---|---|
| `E_KB_UNCOMMITTED`（`sync_download` 门禁） | 本地有未提交增量：先 `sync_submit`，或由用户决定放弃；不得静默丢弃 |
| `E_KB_SYNC_UNAVAILABLE` / `E_KB_SYNC_TIMEOUT` | center 不可达或超时；本地检索继续可用，说明情况并让用户决定是否进入第 3 步 |
| `E_KB_VERSION_NOT_FOUND` | 目标版本不存在；看 `details.available`，不要原样重试 |
| `E_INVALID_PATH`（`kb_reindex`） | workspace 目录不存在；修配置或向用户确认路径 |
| `E_KB_INDEX_CORRUPT` | 重建索引；仍失败则检查 `index.db` 与磁盘空间 |
| `blocked_reason=center_unreachable` | 无法判断是否最新；**不得断言“没有这份知识”** |

## 第 3 步：才允许远程 / 本地控制

**目的**：在第 1、2 步走完后，才把问题带到真实设备上验证或处置。

**前置条件**：第 1 步至少一次 `kb_search`；第 2 步已完成版本判断与必要重试。
**任何一条没完成，不得调用 `ljb_*`。**

**调用顺序**：

```text
ljb_devices(device_id="XXXX-XXXX-XXXX")   → 按设备码精确找
ljb_devices(query="客户名或设备名")         → 按关键字搜索
ljb_connect(device_id="XXXX-XXXX-XXXX", password="...", purpose="排查 N460 报警")
ljb_call(action="...", args={...})
ljb_disconnect(conn_id="conn-...")
```

`ljb_call` 的 `action` 只有七个（通用远程 4 + CRIP 2 + 串口 1），按现场目标选择：

| 分组 | 目标 | action | 说明 |
|---|---|---|---|
| 通用远程 | 在 edge 被控端本机执行 | `exec` | 命令就在被控端跑 |
| 通用远程 | 经 edge 跳 SSH 到第三台主机 | `ssh_exec` | 目标不是被控端本机时使用 |
| 通用远程 | 打 HTTP / HTTPS 接口 | `http_request` | 探接口、取 JSON、查健康页 |
| 通用远程 | 只探端口通不通 | `tcp_probe` | 只做 TCP 连通性探测 |
| CRIP | 扫平台全站路由与接口 | `crip_scan` | 带登录态的平台扫描，参数见 `/crip` |
| CRIP | 调单个平台接口 | `crip_call` | 带登录态的平台业务请求，参数见 `/crip` |
| 串口 | 一次性串口读写 | `serial_exec` | 发一条、看回显、立即关闭 |

示例：

```text
ljb_call(action="exec", args={"command": "systemctl status crip", "timeout_ms": 15000})
ljb_call(action="tcp_probe", args={"host": "10.0.0.20", "port": 8080, "timeout_ms": 3000})
ljb_call(action="ssh_exec", args={"host": "10.0.0.30", "user": "ops", "command": "df -h"})
ljb_call(action="http_request", args={"url": "http://127.0.0.1:8080/health", "method": "GET"})
ljb_call(action="crip_scan", args={...})
ljb_call(action="crip_call", args={...})
ljb_call(action="serial_exec", args={"op": "list", "target": "edge"})
```

**判据**：

- `ljb_devices` 找到目标 → 才 `ljb_connect`；设备码以 `ljb_connect` 的实际结果为准。
- `ljb_connect` 返回 `conn_id` 且会话 ready → 才 `ljb_call`。
- `ljb_call` 拿到明确终态（成功或失败）→ 记录证据；任务结束后 `ljb_disconnect`。

**“本地机器”分支**：若用户要操作的就是 agent 所在机器，**同样先走第 1、2 步**，
不能因为“本地”就跳过查库。控制方式要说明清楚：是直接用本地 shell，还是经本机 edge
的 `ljb_call(action="exec")`。不要含糊地说“在本地执行”。

**唯一例外**：用户明确说“直接连设备、不用查库”时，才可跳过第 1、2 步；此时必须在回复里
注明“**按用户要求跳过查库**”，并且只做用户点名的操作。

**失败怎么办**：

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

## 第 4 步：判断是否值得沉淀

**目的**：把本次任务中真正可复用的经验写回知识库，同时避免制造重复或垃圾笔记。

**判据（值得，满足任一）**：

- 发现了新的故障根因；
- 形成了可复用的排查步骤或处置流程；
- 遇到环境特有的坑（版本、路径、权限、网络边界）；
- 用户明确要求记录。

**判据（不值得）**：

- 一次性查询，没有可复用结论；
- 知识库已有文档覆盖，且本次没有新增内容；
- 排查没有结论，或证据不足。

**值得 → 提交**：

1. 在 `workspace/` 下写好 Markdown，结构建议为：现象 / 根因 / 证据 / 复现 / 结论。
2. 先查重：用第 1 步的 `kb_search` 结果确认是否已有同主题；已有就补写，不新建重复笔记。
3. 调用：

   ```text
   sync_submit(
     changes=[{"path": "知识库/.../笔记.md", "action": "create", "content": "完整正文"}],
     base_version="V1.12",
     summary="补充 N460 报警无输出的排查步骤"
   )
   ```

   `changes` 必填，元素含 `path`、`action`、`content`；提交说明参数名是 **`summary`**。
4. 报告 `submission_id`，并说“已提交，等待审核”，不要说“已同步到中心”。
5. 图片里的文字必须转写进正文（`<!-- ocr -->…<!-- /ocr -->`）；OCR 失败留 `<!-- ocr-failed: 原因 -->`，不能留空。

**不值得 → 不提交**：在回复里用一句话说明“本次无需沉淀，原因：……”，不要沉默跳过。

**失败怎么办**：

| 现象 | 动作 |
|---|---|
| `E_KB_PATH_MISSING` | 路径不存在；核对 `workspace/` 下的真实路径 |
| `E_KB_HASH_MISMATCH` | 内容与基线不一致；重新读取文件后再提交 |
| `E_KB_BASE_VERSION_CONFLICT` / `E_KB_REVISION_CONFLICT` | 基线版本已变；重新 `sync_status` 后基于最新版本重提 |
| `E_KB_SUBMISSION_STATE` | 提交状态不允许该操作；用 `sync_get_submission` 查状态 |
| `E_INVALID_PARAMS` | 检查 `changes` 元素字段与 `action` 取值 |

## 决策表

| 用户说什么 | 走到第几步 | 调用什么 |
|---|---|---|
| “知识库里有没有 X” / “查一下 X 怎么处理” | 第 1 步；命中即止 | `kb_search` → `kb_read` / `kb_outline` |
| “知识库是不是最新” / “中心有没有新版本” | 第 1、2 步 | `kb_search` → `kb_status` → `sync_status` |
| “同步 / 拉一下最新知识库” | 第 1、2 步 | `kb_search` → `sync_status` → `sync_download`（内部重建索引） |
| “连上那台设备看看” / 客户内网 | 第 1 → 2 → 3 步 | `kb_search` → `kb_status` → `ljb_devices` → `ljb_connect` → `ljb_call` |
| “直接连设备，不用查库” | 跳过 1、2，直接第 3 步 | `ljb_devices` → `ljb_connect` → `ljb_call`，并注明跳过查库 |
| “帮我排查这个故障”（可能跨域） | 第 1 → 2 → 3 → 4 步 | 全流程编排 |
| “刚才那个问题解决了，记一下” | 第 1 步查重 → 第 4 步 | `kb_search` → `sync_submit` |

## 失败处理表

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

## 禁止事项

1. **不允许跳过查库直接连设备。** 第 1 步的 `kb_search` 是硬前置；只有用户明确要求
   “直接连设备、不用查库”时才可跳过第 1、2 步，并必须在回复里注明“按用户要求跳过查库”。
   其余任何情况，先查库、再对齐版本、最后才允许 `ljb_*`。
2. **不允许在零命中时编造知识。** 没查到就说“知识库无此内容”；`index_missing` /
   `empty_index` 只能说明索引或镜像有问题，不能当成“知识不存在”的证据。
3. **不允许未经判断就提交。** 第 4 步必须先按“值得 / 不值得”的判据判断；不值得就明确
   说明原因，值得才写文件并 `sync_submit`。不得把一次性查询、已有文档或没有结论的排查
   塞进知识库。
4. **不允许把 `ljb_call` 的实参名写成 `params`。** 正确参数名是 **`args`**；`action` 只有
   `tcp_probe` / `exec` / `ssh_exec` / `http_request` / `crip_scan` / `crip_call` / `serial_exec`
   七个。写错参数名或 action 名会直接报 `E_INVALID_PARAMS`。
5. **不允许静默丢弃未提交改动**，也不允许在 `E_TASK_UNKNOWN` 后自动重放任务。
6. **不允许把“查不到”说成“没有”**；读不到的内容不猜，输出截断、编码错误、OCR 失败
   都要说明。
