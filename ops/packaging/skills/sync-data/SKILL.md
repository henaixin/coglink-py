---
name: sync-data
description: 控制端与 center 的知识库版本同步：看版本、判门禁、提交本地改动、按门禁拉取新版本，以及查看本节点的提交记录。当用户输入 /sync-data、问"中心有没有新版本"、"把这些改动交上去"、"拉一下最新知识库"时使用。只允许调用 sync_* 工具；审核与发布只在 center，客户端没有发布入口。
---

# /sync-data 版本同步与提交

```text
/sync-data 把这次 N460 排查笔记交上去
```

## 何时使用 / 何时不用

- 用：用户输入 `/sync-data`，要查看/拉取 center 新版本，或提交本节点改动。
- 用：需要查看本节点提交状态与本地 diff。
- 不用：需要检索或查重用 `/ask`；需要远程执行用 `/remote`；跨域编排用 `/coglink`。
- 不用：需要审核或发布；控制端没有这些入口，发布只发生在 center。

## 工具边界（硬约束）

允许：`sync_status` `sync_submit` `sync_download` `sync_list_submissions` `sync_get_submission`

禁止：一切 `ljb_*`（远程执行）与 `kb_*`（知识库检索与重建）。

两处最容易越界：

- **查重不属于本 Skill**：提交前先用 `/ask` 确认是不是重复知识。
- **下载后不需要重建索引**：`sync_download` 成功后由客户端内部调用索引重建，本 Skill
  不再手动重建；要复查内容请用 `/ask`。

> 唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

## 主流程与决策顺序

1. **先 `sync_status`，不要先下载**：读 `blocked_reason`、`update_available`、`can_download`、
   `pending_report` 与版本字段。
2. **按固定优先级判门禁**：`center_unreachable` > `uncommitted_changes` > `already_latest` >
   `null`。`center_unreachable` 时不要盲下载；`uncommitted_changes` 时先提交。
3. **拉取**：门禁通过才 `sync_download()`；有镜像走增量，没有走全量。本地已最新时
   `already_latest=true` 不是错误。
4. **提交**：`sync_submit(changes=[...], base_version=..., summary=...)`；提交前用 `/ask` 查重，
   已有同主题用 `modify` 补充，不新建重复笔记。
5. **查看提交**：`sync_list_submissions` / `sync_get_submission`；别人的提交与“不存在”返回
   同一个 `E_AUTH_FORBIDDEN`，不要据此推断提交存在。

## 不可破坏的门禁

- **未提交增量门禁**：`sync_download` 遇到 workspace 有未提交改动会返回 `E_KB_UNCOMMITTED`，
  `details` 带 `count` / `added` / `modified` / `deleted` / `paths_sample`，不下载任何字节。
- **首次同步**：本地还没有镜像时工作区必须为空，否则每个文件都被算成新增，同样报
  `E_KB_UNCOMMITTED`；正解通常是先提交一次。
- **放弃是唯一豁免口**：`discard_uncommitted=true` 必须同时给 1~200 字 `discard_reason`，
  且只能由用户明确决定；Agent 不得自行放弃，也不能替用户编理由。
- **下载后内部重建**：`sync_download` 成功后索引已重建，未提交门禁与模板切换都是原子的；
  不要再调用 `kb_reindex`。
- **提交不等于发布**：`status=pending` 只表示进入审核队列，仍以本地文件身份被检索到。

## 最高风险失败场景

1. 有未提交增量仍反复 `sync_download`：会一直失败；先 `sync_submit`，不要静默丢弃。
2. 未获用户明确同意就 `discard_uncommitted=true`：那是放弃用户数据，不可恢复。
3. 首次同步工作区非空却不知道怎么处理：先提交一次，不要删文件绕过。
4. 把 `V1.9` 与 `V1.10` 按字符串比较：必须按字段数值比较。
5. 把 `pending` 说成“已同步/已发布”：只能说“已提交，等待审核”。
6. 未查重就新建重复笔记：先用 `/ask` 检索，已有主题用 `modify`。
7. 目标版本不存在仍原样重试：看 `details.available`，不要自己拼版本号。
8. 下载中断或 center 不可达就删本地状态：本地镜像与索引仍可用，稍后重试并保留现场。

## 详细参考

- 五个工具、版本语义、门禁、提交与提交记录：[`references/tools.md`](references/tools.md)
- 完整错误表与一致性检查：[`references/errors.md`](references/errors.md)
- 工具名、action 与跨域边界：[`_shared/tool-contract.md`](../_shared/tool-contract.md)
- 共用同步语义：[`_shared/sync-flow.md`](../_shared/sync-flow.md)

## 边界

- **不发布、不审核、不改别人的提交**：client 没有这些入口；不提交凭据与完整对话。
- **不查知识库、不重建索引**：分别属于 `/ask` 与客户端内部逻辑。
- **不自动提交、不自动下载、不自动放弃改动**：三者都需要用户明确同意。
- **不把 `pending` 说成“已发布”**，不把 `duplicates` 说成“已去重”。

---

## 任务

$ARGUMENTS
