# CogLink · Greenfield 开发交接包

> **状态**：✅ 可交付开发。
> **实现方式**：从空仓库开始，三端全部 Python 重写，不兼容旧版本、不导入旧数据、不保留旧 MCP/协议。
> **读者**：承接开发的外部 Agent、后续维护者、项目负责人。

---

## 一、这套文档是什么

这不是“重构讨论稿”，而是新的实现规格。开发 Agent 只能依据这里的文字实现；文字没写的不得自行扩展，冲突时按下面的权威顺序裁定。

| 顺序 | 文档 | 作用 |
|---|---|---|
| 1 | [00 目标架构](00-目标架构.md) | 范围、角色、不可协商决策、17 工具、阶段 |
| 2 | [03 工具契约](03-工具契约.md) | 17 个 MCP 工具、返回、错误码、离线边界与「先提交后拉取」门禁 |
| 3 | [04 中心端两面](04-中心端两面.md) | center 数据模型、`V1.x`、HTTP API、管理页面 |
| 4 | [05 协议](05-协议与版本协商.md) | WS 消息、注册、任务、断线、统一传输 |
| 5 | [06 重构决策](06-重构决策.md) | ADR、安全不变式、非目标、验收门槛 |
| 6 | [07 开发计划](07-开发计划.md) | P0~P6、工作包、依赖、完成定义 |
| 7 | [08 部署与升级](08-部署与升级.md) | 安装、配置、构建、升级、备份 |
| 8 | [09 开发交接书](09-开发交接书.md) | 给实现 Agent 的执行须知 |
| 9 | [10 验收测试](10-验收测试.md) | 必测用例与退出条件 |
| 10 | [11 接口与数据附录](11-接口与数据附录.md) | 配置、DDL、报文、动作 schema |
| 11 | [12 交付包与发布](12-交付包与发布.md) | 四包结构、MCP 配置路径、智能体自安装、CI/CD |

---

## 二、给开发 Agent 的阅读顺序

1. `00`：先明确做什么、不做什么。
2. `09`：按交接书建立工作方式。
3. `03/04/05`：把外部契约读成模型和测试。
4. `07`：按 P0~P6 执行，不跳阶段。
5. `10`：每完成一个工作包就对照验收用例。
6. `08/11`：部署、DDL、配置和示例。
7. `12`：交付包怎么打、装到哪、怎么让智能体自安装（P5 依赖它）。

**不要先读 `01/02`。** 它们只是旧系统历史分析，已标记为禁止作为开发依据；阅读它们只用于理解为什么要避免某些事故，不用于复制字段、状态或流程。

---

## 三、八个冻结结论

| # | 结论 |
|---|---|
| 1 | 控制侧只有 local-client 一个 MCP，center 没有任何 MCP |
| 2 | 知识库版本为 `V<major>.<minor>`，首个发布 `V1.0`；`V1.10 > V1.9` |
| 3 | center 提供管理页面与 `/api/v1/admin/*`，页面和中心端 Agent 共用 |
| 4 | `kb_*` 7 个工具**全程离线**；取新版本必须显式两步——先 `sync_submit`，再 `sync_download`，本地有未提交增量时下载一律被拒 |
| 5 | MCP/WS/HTTP/UI 共用统一错误对象和错误码；unknown 永不自动重试 |
| 6 | **全系统只有两个 token**：`client_token`（控制端唯一，WS + 知识库共用，存 `client.yaml` 链上）与 `edge_token`（被控端**编译期内置**，只用于 enroll）。二者不可互换 |
| 7 | **设备码与连接密码只在首启生成一次**，由 center 生成下发、被控端落盘后长期沿用；唯一性靠 `UNIQUE` 约束判重（撞码重生），日常重启不再 enroll |
| 8 | **设备身份可撤销、总量可封顶**：`reset`（作废身份、下次启动换新码）、`purge`（按最后活动时间批量清理，先 `dry_run`）、`restore`（撤回误操作）都在 Admin API，**不需要人到现场**；`edge.max_devices` 满时按最久未连淘汰，宽限期内与在线的不淘汰，可淘汰数不足则宁可登记失败 |

补充冻结：17 个工具名称与数量不可变（`ljb_*` 5 + `kb_*` 7 + `sync_*` 5）；三端同仓库；无旧版兼容代码；单租户、低并发、**center 只用 SQLite 三文件、不接外部数据库**（迁移 = 停服 + 归档 + 解压启动）；全系统摘要统一 **MD5**（32 字符小写 hex，仅作完整性与去重，不作签名）；控制端 MCP 配置文件里**只放路径不放 token**。

---

## 四、交付物

最终对外是 **4 个可分发的包**，详细结构、命名、MCP 配置路径与流水线见 [12 交付包与发布](12-交付包与发布.md)。

| # | 包 | 内容 | 收件人 |
|---|---|---|---|
| 1 | `coglink-client` | local-client wheel + 4 个 Skill + MCP 配置（**全系统唯一 MCP**） | 控制侧：工程师电脑、ARM64 机器 |
| 2 | `coglink-edge` | PyInstaller 单文件 + 智能体安装协议 + Skill（**无 MCP**，CLI 自检） | 客户现场设备；任何智能体 |
| 3 | `coglink-center` | center wheel + 镜像 + compose/systemd + 管理页面 + OpenAPI | 运维 / 服务器 |
| 4 | `coglink-admin` | 中心端管理 Skill + HTTP 连接配置 + OpenAPI（**无 MCP**，复用管理页面同一套 API） | 中心端管理员 / Agent |

四个包都附 `manifest.json`（逐文件 md5）、`.md5`，并汇总进 `coglink-index.json`。

---

## 五、完成定义

一个工作包完成必须同时满足：

- 实现符合契约，未新增未定义字段/接口/错误码；
- 单元、契约、集成测试通过；
- 有失败路径测试；
- 日志、审计、脱敏符合要求；
- 文档与实现一致；
- 提交运行命令和结果。

最终完成必须满足 `10-验收测试.md` 的 P0 用例全部通过，且无 P0/P1 安全缺陷。

---

## 六、术语

| 词 | 含义 |
|---|---|
| **local-client** | 用户电脑上的 MCP Server，暴露 17 个工具 |
| **center** | 中心端：forward + knowledge + admin |
| **edge-agent** | 客户设备上的任务执行器 |
| **release** | 一次不可变的知识库发布，带 `Vx.y` |
| **submission** | 节点提交、等待审核的知识变更 |
| **workspace** | 用户可编辑的本地知识目录，任何同步流程都不写 |
| **mirror** | center 发布内容的只读缓存，可自动原子更新 |
| **unknown** | 任务可能已执行但无法确认结果；禁止自动重试 |

---

## 七、变更规则

1. 任何影响工具 schema、错误码、HTTP 资源、WS 消息、权限或数据安全的改动，必须修改本目录文档并记录版本。
2. 实现 Agent 不得以“实现方便”为由自行改变外部行为。
3. 发现文档缺口时，不影响外部契约的可自行选择最简单方案并记录；影响契约的必须停止并报告。
4. 所有新增决策写入 `06-重构决策.md`，并在本文件更新日志留下记录。

---

## 八、旧文档边界

| 文档 | 定位 |
|---|---|
| `01-现状-lanjumpbox任务链路.md` | 旧系统历史，禁止作为开发依据 |
| `02-现状-知识库与同步.md` | 旧系统历史，禁止作为开发依据 |

如果需要理解某条安全不变式的事故背景，可以读 01/02 和 06 的对照；除此之外不要引用旧实现。

---

## 更新日志

| 日期 | 变更 |
|---|---|
| 2026-11-09 | 建立目标架构与五项架构决策 |
| 2026-11-10 | 改为 Greenfield 交付：删除旧版兼容、旧数据迁移、旧 MCP 与三批上线；新增开发交接书、验收测试、接口与数据附录 |
| 2026-11-10 | 新增 `12 交付包与发布`：四包结构、MCP/Skill 落点表、edge 智能体自安装协议、CI/CD 阶段；`07/09/10` 补交付工作包 |
| 2026-11-10 | 按确认修正：**仅控制端有 MCP**（edge 与 admin 均无）；admin 走 HTTP 复用管理页面同一套 API；client 增 arm64 产物与 Pi Agent / TRAE Work 落点 |
| 2026-11-10 | 指令组由 6 收敛为 5（总数 20）：`ljb_state` → `ljb_session`（复数语义）；`ljb_list_devices` + `ljb_get_system_info` 合并为 `ljb_devices`；`shell`/`encoding` 改由 `ljb_connect` 返回 |
| 2026-11-10 | 澄清 `Pi` 指 **Pi Agent**（非硬件），补其 MCP（`~/.pi/agent/mcp.json`）与 Skill（`~/.pi/agent/skills/`）落点、`timeout`/`exposure` 必设项；新增「客户端超时必须大于服务端 deadline」硬规则；签名改为暂不引入并在 index 留位；`ljb_devices` 单台查询只答在线状态 |
| 2026-11-10 | 摘要算法定为 **MD5 唯一算法**（不作签名）：全仓 `sha256` → `md5`，`manifest_md5`/`blob_md5`/`params_md5` 同步改名，`.sha256` 附件改 `.md5`；`12 §9.6` 重写为「能力边界 + 三条升级触发条件」；`12 §9.3` 修掉 edge/admin 仍含 `mcp/**` 的残留 |
| 2026-11-10 | 工具面 20 → **17**：删除 `sync_publish`、`sync_set_submission_status`、`sync_mark_applied`（审核/发布只在 center，applied 内部自动上报）；检索组数量不变但补 `kb_read.offset`+`truncated`、`kb_search.truncated`、`kb_backlinks.direction`、`kb_outline` 结构化输出、`kb_status` 去掉中心版本、`kb_reindex` 去掉 `version`、`kb_extract` 加格式与体积上限；新增 `E_KB_PATH_MISSING` / `E_EXTRACT_UNSUPPORTED` / `E_EXTRACT_FAILED` |
| 2026-11-10 | **推翻「未命中自动同步」**：`kb_*` 7 个工具改为**零网络**，删除 `auto_sync` 与负缓存；检索不命中返回 `miss.next=["sync_status"]`；取新版本改为显式两步 `sync_status → sync_submit → sync_download`；`sync_download` 新增未提交增量门禁与 `E_KB_UNCOMMITTED`，唯一豁免为 `discard_uncommitted` + `discard_reason`（写 `sync-audit.log`）；`sync_status` 新增 `uncommitted`/`can_download`/`blocked_reason`；`06` 新增 D14/D15、S15/S16 与推翻记录，安全不变式 14 → 16 |
| 2026-11-10 | **TRAE 只适配 TRAE Work，不适配 Trae IDE**。核对官方文档后推翻两处旧判断：① TRAE Work **原生支持 Agent Skills**（`~/.trae/skills`、`<project>/.trae/skills/`，标准 `SKILL.md`），原「无 Skill 目录、降级为 `.trae/rules/`」作废；② 全局 MCP 走应用内 `Settings > MCP` 面板、底层路径未公开，安装器改为只出可粘贴片段 + 三步说明，仅在 `~/.trae/mcp.json` 已存在时合并。新增实据：超时须写在 `env` 的 `START_MCP_TIMEOUT_MS`/`RUN_MCP_TIMEOUT_MS`（**毫秒**）、`command` 不得含空格（否则条目静默失效）；`12` §3.5/§7.1/§7.2/§7.4/§8/§9.4/§10.3/§十一 与 `10` MCP-008 同步，`12 §10.3` 新增 MCPI-006/007 |
| 2026-11-10 | **凭据模型收敛为两个 token**（`06` D16/D17、`00` §8.1.1）：控制端 `client_token` 一个值同时做 WS 注册与 `/api/v1/kb/*`（原 `client_secret` + `node_token` 合并，旧字段出现即启动失败），存 `client.yaml` 链上、MCP 配置文件只放路径；被控端 `edge_token` **编译期内置**、只用于 `POST /api/v1/edge/enroll` 申领 `device_id` + `device_secret`（`install_id` 幂等、批次可吊销、限流留痕），长期凭据是 `device.json`（0600）。三凭据按入口绑定、互不通用（新增不变式 S17/S18）；`kb_node` 去掉第二份 token 哈希；`sync_list_submissions`/`sync_get_submission` 改为 `scope=self` 且用 `client_token` 即可（不再需要 operator 只读 token）；新增 `TOK-001~012`、`AGT-008/009`、`EDGE-014` 与 `E_EDGE_ENROLL_RATE`；`12 §10.3` 用例编号改 `MCPI-` 前缀，全文档集编号不再冲突 |
| 2026-11-10 | **设备身份规则固化**（`05` §3.1.1 重写、`06` D18/D19、S19~S21）：设备码与连接密码**只在首启生成一次**，之后长期沿用，日常重启不再 enroll（`device.json` 存在时抓包 0 条 enroll）；查重改为 **`INSERT` + UNIQUE 约束撞码重生**（≤8 次，禁止先查后插），格式在入口校验；`principal` 新增 `device_code`（部分唯一索引）/`install_id`/`superseded_by`，`edge_enroll_event` 新增 `result` 四值；`device_secret` 只在下发响应出现一次、center 只存哈希；**center 明确只用 SQLite 三文件**，`08 §9.1` 新增整机迁移步骤（停服→归档→解压→`db upgrade`→启动，被控端与控制端均无需重新登记），`07` 新增 P4-08；`10` 新增 TOK-013~018 与 DB-007~009，`12 §9.4` 新增三条门禁 |
| 2026-11-10 | **设备身份可撤销 + 配额淘汰**（`06` D20、S22/S23，不变式 21 → 23；`05` §3.1.2；`04` §7.5）：新增 `POST /admin/edge/devices/{id}/reset`（作废身份→设备得到 `E_DEVICE_RESET`→自动换码，旧记录记 `superseded_by`）、`/restore`（撤回误操作）、`/purge`（按最后活动时间批量禁用，`dry_run` 先行，单批 `purge_batch_limit`=200）；`GET /admin/edge/devices` 增 `sort=last_seen_at`/`order`/`state`/`days_since_seen`；enroll 增 `rotate_identity` 与「命中已作废记录强制换码」分支，**修掉 `--force-new` 被 `install_id` 幂等吃掉、只能拿回原码的既存冲突**；`principal` 新增 `reenroll_required_at`/`purged_at`/`purge_reason`/`evicted_by_device_id`，`install_id` 改部分唯一索引；新增配额配置 `edge.max_devices`/`eviction`/`eviction_grace_hours`/`eviction_cooldown_hours` 与 `E_DEVICE_RESET`/`E_DEVICE_EVICTED`/`E_EDGE_QUOTA`；`10` 新增 TOK-019~026、ADMIN-015/016、DB-010；`07` 新增 P1-04c 与 P4-02b |
