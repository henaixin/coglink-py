---
name: coglink
description: CogLink 控制端唯一可跨域编排的 Skill，强制「先查库 → 对齐知识库版本 → 才允许远程或本地控制 → 判断是否沉淀」四步流程；任何一步没有走完，不得进入下一步。当用户没有明说 /ask、/remote、/sync-data，或一个请求同时牵涉查库、远程排查与沉淀同步时使用。
---

# CogLink 总编排：强制四步流程

这是**产品行为要求**，不是建议。控制端只有一个 MCP server（名 `coglink`），共 **17 个工具**。
只有本 Skill 可以跨 `kb_*`、`ljb_*`、`sync_*` 三个前缀调度；`ask` / `remote` / `sync-data`
各自只允许自己那一组前缀，互不替代。

**顺序固定：先查库 → 查不到先对齐版本 → 才允许控制设备 → 最后判断是否沉淀。**
跳步、倒序、边排查边提交，都算流程违规。

## 何时使用 / 何时不用

- 用：请求未指定子 Skill，或同时牵涉查库、远程排查、设备控制与知识沉淀。
- 用：需要把 `kb_*`、`ljb_*`、`sync_*` 串成一次有顺序的跨域任务。
- 不用：用户明确调用 `/ask`（只读问答）、`/remote`（只做远程）、`/sync-data`（只做同步）。
- 不用：纯聊天或与 CogLink 三端无关的任务。
- 例外：用户明确说“直接连设备、不用查库”时，可跳过第 1、2 步，但必须注明“按用户要求跳过查库”。

## 工具与 action 边界（硬约束）

`kb_` 7 个：`kb_search` `kb_outline` `kb_read` `kb_backlinks` `kb_status` `kb_extract` `kb_reindex`

`ljb_` 5 个：`ljb_devices` `ljb_connect` `ljb_call` `ljb_session` `ljb_disconnect`

`sync_` 5 个：`sync_status` `sync_submit` `sync_download` `sync_list_submissions` `sync_get_submission`

`ljb_call` 的 action 只有 7 个：`tcp_probe`、`exec`、`ssh_exec`、`http_request`、
`crip_scan`、`crip_call`、`serial_exec`。实参名是 **`args`**，不是 `params`。

> 唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

## 四步主流程

1. **先查库（强制）**：任何任务至少一次 `kb_search`；命中后用 `kb_read` / `kb_outline` 读正文，
   再决定回答或执行。
2. **零命中才对齐版本**：`kb_status` + `sync_status`。本地落后才 `sync_download`，成功后直接
   用**同一 query** 重试一次；仍零命中才明确说“知识库无此内容”，由用户决定是否继续。
3. **才允许远程 / 本地控制**：第 1、2 步完成后，才可 `ljb_devices` → `ljb_connect` →
   `ljb_call` → `ljb_disconnect`。操作 agent 所在机器也不能跳过查库。
   - **CRIP 按需加载门禁**：首次执行 `crip_scan` / `crip_call` 前，先加载 crip 内容。
     首选宿主 skill loader（`skill(name="crip")`），不可用再读 `../crip/SKILL.md`；
     需要路径/字段时只补读 crip 的 `references/fields.md`，其余参考按需再取。
     加载失败就停止 CRIP 动作并转交 `/crip`，不得猜测 CRIP 路径或字段。
     触发条件与加载顺序见 [`references/crip-handoff.md`](references/crip-handoff.md)。
4. **最后判断是否沉淀**：只有可复用、已验证的新知识才写 Markdown 并 `sync_submit`；
   不值得就用一句话说明原因。

## 关键判据

- `rows` 非空 = 命中；`no_local_match` = 库里有文档但没匹配；`index_missing` / `empty_index`
  **不等于没有知识**，先建索引或拉镜像。
- 版本按 `V<major>.<minor>` **逐段数值比较**，例如 `V1.10 > V1.9`，不能按字符串排序。
- `sync_download` 遇到本地未提交增量会返回 `E_KB_UNCOMMITTED`；只能先 `sync_submit`，或由用户
  明确同意后放弃。下载成功后客户端内部重建索引，不要再手动重建。
- `ljb_connect` 返回 `conn_id` 且会话 ready 后才可 `ljb_call`；设备码以实际连接结果为准。
- `E_TASK_UNKNOWN` 表示已下发但结果未知，**禁止自动重试**，必须人工确认现场。
- 提交成功只说“已提交，等待审核”，不要说“已同步到中心”；`pending` 不是发布。

## 最高风险失败场景

1. 跳过 `kb_search` 直接连设备：流程违规；唯一例外是用户明确要求并已在回复中注明。
2. 把零命中或索引缺失说成“知识库里没有”：只能说自己这些检索词没命中。
3. 本地有未提交改动却反复 `sync_download`：会一直失败，且不得静默 `discard_uncommitted`。
4. 本地与中心版本误按字符串比较：可能把落后判断成最新。
5. 把 `ljb_call` 实参写成 `params` 或使用未知 action：直接 `E_INVALID_PARAMS`。
6. 会话失效后静默切换设备：必须重新 `ljb_connect`，不得复用旧 `conn_id`。
7. `E_TASK_UNKNOWN` 后自动重放删除、重启或改配置命令：可能重复执行，必须先确认现场。
8. 未判断复用价值就提交：会制造重复笔记；先查重，已有主题用补充而不是新建。

## 详细参考

- 四步流程、工具分组、版本门禁与决策表：[`references/flow.md`](references/flow.md)
- 分步故障速查与完整错误表：[`references/errors.md`](references/errors.md)
- coglink 内调用 CRIP 前的按需加载与交接：[`references/crip-handoff.md`](references/crip-handoff.md)
- 工具名、action 与跨域边界：[`_shared/tool-contract.md`](../_shared/tool-contract.md)
- 共用方法论：[知识检索与沉淀](../_shared/knowledge-flow.md)、
  [远程排查](../_shared/remote-flow.md)、[版本同步](../_shared/sync-flow.md)

## 禁止事项

1. 不允许跳过查库直接连设备，除非用户明确要求且回复已注明。
2. 不允许在零命中时编造知识，或把检索失败当成“知识不存在”。
3. 不允许未经判断就提交，也不允许静默丢弃未提交改动。
4. 不允许写错 `ljb_call` 的 `args` / action 名，或把 `exec` 当跳板访问第三台主机。
5. 不允许在 `E_TASK_UNKNOWN` 后自动重放任务，或把 `pending` 说成“已发布”。
6. 不允许未加载 crip 就调用 `crip_scan` / `crip_call`，或把 CRIP 字段表复制进本 Skill。
