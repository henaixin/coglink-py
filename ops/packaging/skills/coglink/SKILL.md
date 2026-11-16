---
name: coglink
description: CogLink 控制端总入口，也是唯一可跨域编排的 Skill。当用户没有明说 /ask、/remote、/sync-data，或一个请求同时牵涉「查知识库 + 远程排查 + 沉淀同步」时使用。它按 17 个工具的三个前缀把工作分派给 ask / remote / sync-data，并给出安装后的五步验证流程。
---

# CogLink 控制端总编排

控制端只有一个 MCP server（名 `coglink`），共 **17 个工具**，按前缀分三组。
三组的连接边界互不相同，**不能互相替代**：

| 前缀 | 数量 | 领域 | 连接边界 | 专属 Skill |
|---|---:|---|---|---|
| `kb_` | 7 | 本地知识库检索与读取 | 纯本地；只有 `kb_extract` 会访问用户给的 URL | `ask` |
| `ljb_` | 5 | 远端设备操作 | center 的 WS，转发到 edge 执行 | `remote` |
| `sync_` | 5 | 与 center 的版本同步 | center 的 `/api/v1/kb/*` | `sync-data` |

## 工具全景（名称与数量都是冻结点）

| 工具 | 归属 | 性质 | 职责 |
|---|---|---|---|
| `kb_status` | `ask` | 只读 | 本地体检：工作区、镜像版本、索引、未提交计数、断链图 |
| `kb_search` | `ask` | 只读 | 全文检索，多词为 AND，`limit` 1~50 |
| `kb_outline` | `ask` | 只读 | 按目录与来源分组的大纲 |
| `kb_read` | `ask` | 只读 | 读原文，`offset` / `max_lines` 分页 |
| `kb_backlinks` | `ask` | 只读 | `[[wikilink]]` 反链与出链 |
| `kb_extract` | `ask` | 只读 | PDF/Word/PPT/HTML/URL 转 Markdown，不落盘 |
| `kb_reindex` | `ask` | 写索引 | 从本地工作区与受管镜像重建索引 |
| `ljb_devices` | `remote` | 只读 | 设备快照查询与搜索 |
| `ljb_connect` | `remote` | 执行 | 建立会话 |
| `ljb_call` | `remote` | 执行 | 下发四个 action 之一 |
| `ljb_session` | `remote` | 只读 | 查会话，不联网 |
| `ljb_disconnect` | `remote` | 执行 | 断开会话，幂等 |
| `sync_status` | `sync-data` | 只读 | 版本与下载门禁的唯一决策工具 |
| `sync_submit` | `sync-data` | 写 | 创建提交，进入 center 审核队列 |
| `sync_download` | `sync-data` | 写本地 | 过门禁后下载并原子切换受管镜像 |
| `sync_list_submissions` | `sync-data` | 只读 | 只列本节点提交 |
| `sync_get_submission` | `sync-data` | 只读 | 单条提交的元数据与本地 diff |

**只有本 Skill 可以跨前缀调度。** 其余三个各自只允许自己那一组前缀。

## 何时用 / 何时不用

| 用户说 | 走哪里 |
|---|---|
| "知识库里有没有 X" / `/ask` | `ask` |
| "连上那台设备" / `/remote` / 客户内网 | `remote` |
| "同步知识库" / "交一下改动" / `/sync-data` | `sync-data` |
| "帮我排查这个故障"（可能要查库 + 远程 + 沉淀） | **本 Skill** |
| 一句话里同时出现两个领域 | **本 Skill**，串行编排 |

用户已经点名某个 Skill、或请求只落在单一前缀时，直接交给它；入口不做二次包装。

## 调度规则（硬约束）

1. **默认一个请求只走一条流。** 确实需要跨域时才编排，并把理由说出来。
2. **先本地后远程、先只读后写入。** 不允许先连设备再回头查库，也不允许边排查边提交。
3. **不替用户做危险决定**：不自动提交、不自动放弃改动、不连没有凭据的设备、
   收到 `E_TASK_UNKNOWN` 不重放。
4. **每一步说清在做什么**，远程步骤尤其要说明"现在从被控端执行……"。
5. **跨域状态不放在工具里**：MCP 调用之间没有记忆，跨轮信息必须落台账。

## 意图判定

知识 → `ask`；设备 → `remote`；版本 → `sync-data`；两件以上 → 本 Skill 编排。
拿不准就问一句，不要靠猜选一条流就开跑。

## 跨域闭环与出口条件

```text
① 假设 → ② 查库（kb_*）→ ③ 远程验证（ljb_*，需用户给凭据）
   → ④ 结论 → ⑤ 提交（sync_*，用户明确要求时）
```

达到任一条件即停：最多 **4 轮**（一轮 = 一个假设 + 一次取证）；查库连续 **2 轮无新命中**
停止检索；远程连续 **2 轮无新信息** 停止执行；无法解决就输出"待补知识"条目。

## 排查台账（必须落文件）

跨轮状态不能留在 MCP 里。不落台账，第二轮就会重复查同一个关键词：

```markdown
| 轮次 | 假设 | 证据（命令/命中文档） | 结论 | 已排除 |
|---|---|---|---|---|
| 1 | 网卡 down | `ip a` 显示 UP | 排除 | ✓ |
| 2 | 端口未监听 | `ss -lntp` 无 8080 | 确认 | |
```

台账同时是第 ⑤ 步的素材。

## 失败处理表

| 错误码 | 出现在 | 原因 | 动作 |
|---|---|---|---|
| `E_INVALID_PARAMS` | 任意工具 | 参数形状或范围不合法 | 按 `hint` 改参数，别原样重试 |
| `E_TASK_NOT_STARTED` | `ljb_*` | 没连上、会话没了、任务没下发 | 确定未执行，可重连后重试一次 |
| `E_SESSION_EXPIRED` | `ljb_*` | 会话已失效（过期或状态非 ready） | 重新 `ljb_connect` |
| `E_DEVICE_OFFLINE` / `E_DEVICE_NOT_FOUND` | `ljb_*` | 没在线 / 没登记或快照里没有 | 让对方查进程；核对设备码，以 `ljb_connect` 为准 |
| `E_TASK_UNKNOWN` | `ljb_call` | 已下发但没拿到结果 | **禁止自动重试**，人工确认现场 |
| `E_TASK_FAILED` | `ljb_call` | 动作明确失败或超时被终止 | 看 `details` 与 `stderr`，改命令 |
| `E_BUSY` / `E_TTL_EXCEED` | `ljb_call` | 队列满未执行 / `deadline_ms` 超上限 | 退避重试一次 / 压到 30 分钟内 |
| `E_KB_UNCOMMITTED` | `sync_download` | 本地有未提交增量 | 先 `sync_submit`，或由用户决定放弃 |
| `E_KB_SYNC_UNAVAILABLE` / `E_KB_VERSION_NOT_FOUND` | `sync_*` | center 不可达 / 目标版本不存在 | 本地照常可用，稍后重试；版本看 `details.available` |
| `E_EXTRACT_FAILED` / `E_EXTRACT_UNSUPPORTED` | `kb_extract` | 解析失败 / 格式不支持 | 换格式或要原件，别循环重试坏文件 |
| `E_AUTH_UNAUTHORIZED` / `E_AUTH_FORBIDDEN` | `ljb_*`、`sync_*` | 凭据无效，或读了不属于本节点的资源 | 重配凭据；不要绕过 |
| `E_UNAVAILABLE` | `ljb_*`、`sync_*` | 等应答超时 / HTTP 5xx | 稍后重试，不要当"设备坏了" |

## 边界

- **不做图片同步。** 同步链路只传 Markdown，图在别的节点就是断链。入库前必须把图里的
  文字转写进正文（`<!-- ocr -->…<!-- /ocr -->`）；OCR 失败留
  `<!-- ocr-failed: 原因 -->`，不能留空。
- **不把 `ask` 的结论直接送去远程执行**：笔记可能过期，版本与环境要现场核对。
- **不自动同步、不自动提交、不发布**：控制端没有发布入口，发布权只在 center。
- **不把"查不到"说成"没有"**；**读不到的内容不猜**（无 OCR、编码错、输出截断都要说明）。

## 安装后验证流程（五步）

全部通过才说明"包装好了、工具看得见、三条流各自可用"。不要只看进程起没起。
每步都给出期望结果与失败处置，**不要跳步**。

### 第 1 步：`doctor`

```sh
coglink-client doctor --config ~/.config/coglink/client.yaml
```

期望：退出码 **0**，逐行打印配置 id、`state_dir` 可写、`tasks.db` 可用、
`client_token：已配置`、`center.ws_url`、`MCP 工具面：17 个工具（5 + 7 + 5）`，末行 `结论：ok`。

| 现象 | 处置 |
|---|---|
| `state_dir 不可写` | 修目录权限，或用 `--prefix` 重装到可写位置 |
| `client_token：缺失` | 用 `coglink-client init --token-file <path>` 写入，不要命令行明文传 |
| 工具面数量不是 17 | 版本不对或注册表被改，重装覆盖旧条目 |

### 第 2 步：17 个工具可见

在 MCP 客户端里列一次工具，期望**恰好 17 个**、名称完全一致：

- 指令组 5 个：`ljb_call`、`ljb_connect`、`ljb_disconnect`、`ljb_session`、`ljb_devices`
- 检索组 7 个：`kb_search`、`kb_outline`、`kb_read`、`kb_backlinks`、`kb_status`、
  `kb_extract`、`kb_reindex`
- 同步组 5 个：`sync_status`、`sync_submit`、`sync_download`、`sync_list_submissions`、`sync_get_submission`

| 现象 | 处置 |
|---|---|
| 一个都看不到 | 核对安装回执的 `mcp` 字段与客户端配置里的 `coglink` 条目，`command` 必须是绝对路径，然后重启客户端 |
| 只看到一部分 | 客户端启用了脚本沙箱或工具过滤（Pi Agent 需 `exposure=direct`），关掉白名单 |
| 数量不是 17 | 先确认连的是本版本 `coglink-client`，再重跑安装器 |

### 第 3 步：一次 `kb_search`

```text
kb_search(query="任意一个本地确实存在的词", limit=10)
```

期望：返回 `{keys, rows}`，`keys` 固定五列 `path/title/tags/score/origin`。
零命中也是成功：`rows` 为空，`miss` 给出 `reason` 与 `next: ["sync_status"]`。

| 现象 | 处置 |
|---|---|
| `reason=index_missing` / `empty_index` | `kb_reindex` 重建索引；确认工作区或镜像里真有 Markdown |
| 工具报错 | 检查 `knowledge.state_dir` 可写、`index.db` 未损坏 |

### 第 4 步：一次 `sync_status`

```text
sync_status()
```

期望：返回 `local_version`、`applied_version`、`center_latest`、`update_available`、
`uncommitted`、`can_download`、`blocked_reason`、`last_sync`、`pending_report`、`warnings`；
`blocked_reason` 只会是 `null` / `uncommitted_changes` / `already_latest` /
`center_unreachable`。

| 现象 | 处置 |
|---|---|
| `center_unreachable` | 降级结果，不是工具失败；本地检索照常，稍后重试 |
| `uncommitted_changes` | 交给 `sync-data`：先 `sync_submit` 再 `sync_download` |
| 工具直接报错 | 核对 `client_token` 与 center 的 `/api/v1/kb/*` 认证配置 |

### 第 5 步：一次 `ljb_devices`

```text
ljb_devices()
```

期望：返回 `{devices, total, truncated, fetched_at, stale}`。

| 现象 | 处置 |
|---|---|
| `fetched_at=null` / `stale=true` | 确认 client 已注册成 `role=client`，稍后重试 |
| 列表为空 | **不代表离线**（空快照也算 stale）；去 center 管理页确认设备已登记 |
| 单台查询 `E_DEVICE_NOT_FOUND` | 只说明快照里没有，不代表设备不存在 |

五步都通过后，再按用户的实际请求进入 `ask` / `remote` / `sync-data`。

## 常见组合

**"客户现场 N460 报警，帮我看看"**

```text
1. kb_search("N460 报警") → kb_read(命中路径)，确认版本与适用条件
2. 有现成流程就按流程走；缺步骤记为待补
3. 需要现场验证 → 请用户给 device_id 与 password → 交给 remote
4. 值得沉淀 → 交给 sync-data（先查重，写补充不新建）
```

**"刚才那个问题解决了，记一下"**

```text
1. 整理成结构化笔记：现象 / 根因 / 证据 / 复现 / 结论
2. 先查重（ask）：已有同主题就补写，不新建重复笔记
3. 图里的文字必须转写进正文，保留原图引用
4. 交给 sync-data：sync_status → sync_submit → 报告 submission_id
5. 说"已提交，等待审核"，不要说"已同步到中心"
```
