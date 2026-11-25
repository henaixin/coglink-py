# 客户端 Skill 路由指南（唯一权威）

本文件回答“这个请求应先由哪个 client Skill 接管”，以及越界时该转到哪里。
工具名、`ljb_call` action 与冻结数量仍以 [`tool-contract.md`](tool-contract.md) 为准；
本文件不新增工具，也不改变任何运行时行为。

## 判定顺序

1. **显式 slash command 优先**：`/ask`、`/remote`、`/crip`、`/sync-data` 只要请求仍在其边界内，
   就由该 Skill 接管，不要因为“看起来像编排”而改走 `coglink`。
2. **单域请求用专用 Skill**：只涉及知识库用 `ask`，只涉及远程设备用 `remote`，
   只涉及 CRIP 平台用 `crip`，只涉及同步用 `sync-data`。
3. **跨域或未显式指定用 `coglink`**：请求同时牵涉 `kb_` + `ljb_` + `sync_`，或用户没有明确
   slash command 时，由 `coglink` 执行“先查库 → 对齐版本 → 才允许控制 → 判断沉淀”四步编排。
   跨域任务里包含 CRIP 动作（`crip_scan` / `crip_call`）时，`coglink` 必须在首次 CRIP 动作前
   **按需加载 crip**（`skill(name="crip")` 或 `../crip/SKILL.md`），并且不复制/内联 JSON 字段表；
   加载失败就转交 `/crip`。
4. **CRIP 平台写操作归 `crip`，跨域任务除外**：单一 CRIP 平台写操作走 `crip`；
   若同一任务还牵涉 `kb_*`、`sync_*` 等跨域步骤，按第 3 条由 `coglink` 编排并按需加载 crip。
   通用设备连接、进程、端口、串口等操作走 `remote`。
5. **纯知识归 `ask`，纯同步归 `sync-data`**：只问资料不执行、只拉取或提交不做检索时，不要用
   `coglink` 绕一圈。

`/crip` 明确指向 `crip`；CRIP-only 请求即使没有 slash command，也由 `crip` 接管。

显式命令若已经越界（例如 `/ask` 后面要求连设备执行），不能为了保留命令而跨前缀调用；
按第 3 条升级到 `coglink`，并在回复里说明升级原因。

## Skill 路由卡

| Skill | 何时使用 | 何时不用 | 允许工具前缀 | 禁止工具前缀 | 输出期待 |
|---|---|---|---|---|---|
| `coglink` | 未指定子 Skill，或请求跨查库、远程排查、设备控制与沉淀；需要固定四步编排 | 显式命令且仍在单域边界内；纯聊天；纯单域任务 | `kb_*`、`ljb_*`、`sync_*` | 无前缀禁区，但禁止绕过四步流程 | 用四步结构说明查了什么、做了什么、是否沉淀，并给证据与未完成项 |
| `ask` | `/ask`、公司内部知识、历史故障、设备经验、资料核实；只需只读回答 | 需要连设备执行、提交或拉取知识、CRIP 平台操作、跨域编排 | `kb_*`（全部只读） | `ljb_*`、`sync_*` | 带来源、版本或路径的只读回答；证据不足时明确说“未检索到/以下为推断” |
| `remote` | `/remote`、连接设备、通用远程排查、会话管理、串口、进程/端口/日志动作 | 查知识库、提交或拉取知识、CRIP 平台业务写操作 | `ljb_*` | `kb_*`、`sync_*` | 说明设备与会话、执行的 action、原始证据、结果未知语义与断开状态 |
| `crip` | `/crip`、登录客户平台、扫接口、CRIP 平台写操作、平台任务与引擎诊断 | 只查资料、只做同步、纯通用远程或串口、绕过登录态直打平台业务接口 | `ljb_*`（平台通道仅用 `crip_scan` / `crip_call`，宿主诊断用其它 action） | `kb_*`、`sync_*`；以及绕过登录态的平台业务 HTTP | 说明平台路径/action、`executed_on`、写后回读与引擎二次验证、会话是否释放 |
| `sync-data` | `/sync-data`、查看中心版本、拉取新版本、提交本节点改动、查看提交记录 | 检索或查重、远程执行、CRIP 平台操作、跨域编排 | `sync_*` | `kb_*`、`ljb_*` | 说明门禁、版本与提交状态；`pending` 只能说“已提交，等待审核” |

## 场景路由表

每行的 Primary skill 必须恰好一个；First action 是接管后的第一个动作，不是完整流程。

| Primary skill | 真实中文意图 | 期望首个动作 | 路由理由 |
|---|---|---|---|
| `ask` | 知识库有没有 N460 报警排查记录？ | `kb_status` → `kb_search` | 纯知识只读 |
| `ask` | 帮我看下公司内网 CRIP 历史故障怎么排查 | `kb_status` → `kb_search` | 先查已有经验，不碰设备 |
| `ask` | `/ask 这个报错以前遇到过吗` | `kb_status` → `kb_search` | 显式命令且仍在 `kb_*` 边界内 |
| `remote` | 连设备看服务 | `ljb_devices` → `ljb_connect` | 通用设备操作，单域远程 |
| `remote` | 直接连设备不用查库，重启一下服务 | `ljb_connect` | 用户明确跳过查库，保留“直接连接”边界 |
| `remote` | 串口发一条查询指令 | `ljb_call(action="serial_exec", args={...})` | 串口是一次性远程 action |
| `remote` | 客户内网 192.168.11.88 看一下进程 | `ljb_devices` → `ljb_connect` | 通用远程诊断 |
| `crip` | CRIP 加摄像头/建任务/调阈值 | `crip_scan` → `ljb_call(action="crip_call")` | CRIP 平台写操作 |
| `crip` | 查平台接口 | `crip_scan` | 扫平台路由与接口，单域 CRIP |
| `crip` | 平台任务不报警，查告警回调 | `ljb_connect` → `crip_scan` → `ljb_call(action="crip_call")` | 平台业务对象与平台接口 |
| `crip` | `/crip 帮我看下平台有哪些菜单和路由` | `crip_scan` | 显式命令且仍在平台边界内 |
| `sync-data` | 提交排查笔记 | `sync_status` | 只提交，不做知识检索 |
| `sync-data` | 拉最新知识库 | `sync_status` → `sync_download` | 先判同步门禁，再下载 |
| `sync-data` | 中心有没有新版本 | `sync_status` | 纯版本查询 |
| `sync-data` | 查看我的提交记录 | `sync_status` → `sync_list_submissions` | 纯提交记录查询 |
| `coglink` | 查库+远程+沉淀 | `kb_search` | 同时跨 `kb_*`、`ljb_*`、`sync_*` |
| `coglink` | 查完资料帮我连设备重启，再把结论入库 | `kb_search` | 多域必须走四步编排 |
| `coglink` | 没指定命令，检查知识库和客户平台 | `kb_search` | 无显式命令，默认 `coglink` |
| `coglink` | `/ask 顺便连设备重启` | `kb_search` | 显式命令已越界，升级为跨域编排 |
| `coglink` | 把知识库版本和远程设备都看一下 | `kb_search` | 知识库与远程设备跨域 |
| `coglink` | 查库+CRIP+沉淀：先查知识库，再按需加载 crip 操作客户平台，最后判断是否入库 | `kb_search` | 跨 `kb_*` 与 CRIP；coglink 编排，crip 字段不复制 |

## 跨 Skill 升级表

| 从 | 触发条件 | 升级到 | 首个动作 |
|---|---|---|---|
| `ask` | 需要中心最新版本、拉取或提交同步内容 | `sync-data` | `sync_status` |
| `remote` | 需要查历史故障、配置说明或已知问题文档 | `ask` | `kb_status` → `kb_search` |
| `crip` | 需要宿主机、容器、进程、端口或临时接收端诊断 | `remote` | `ljb_devices` → `ljb_connect` |
| 任意专用 Skill | 请求跨 `kb_*`、`ljb_*`、`sync_*` 多个前缀 | `coglink` | `kb_search`；用户明确跳过查库时从 `ljb_connect` 开始并注明 |

## 硬边界

- **只有 `coglink` 可以跨 `kb_*` / `ljb_*` / `sync_*` 调度。**
- `ask`、`remote`、`crip`、`sync-data` 只能使用各自允许的前缀；遇到另一个前缀的需求必须停下，
  明确说“这一步需要 `/ask`、`/remote`、`/crip` 或 `/sync-data`”，不得顺手调用。
- `crip` 与 `remote` 都使用 `ljb_*`，但职责不同：平台业务写操作归 `crip`，通用设备与宿主诊断
  归 `remote`；CRIP 需要宿主诊断时按升级表转 `remote`，不要用 `http_request` 绕过平台登录态。
- 跨域任务里的 CRIP 动作由 `coglink` 按需加载 crip 后执行；不得把 crip 的字段表或端点明细
  复制进 `coglink`。
- 专用 Skill 即使只“借用一次”其它前缀，也视为越界；跨域只能整体交给 `coglink`。
