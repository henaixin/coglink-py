---
name: sync-data
description: 控制端与 center 的知识库版本同步：看版本、判门禁、提交本地改动、按门禁拉取新版本，以及查看本节点的提交记录。当用户输入 /sync-data、问"中心有没有新版本"、"把这些改动交上去"、"拉一下最新知识库"时使用。只允许调用 sync_* 工具；审核与发布只在 center，客户端没有发布入口。
---

# /sync-data 版本同步与提交

```text
/sync-data 把这次 N460 排查笔记交上去
```

## 工具边界（硬约束）

| 允许 | 工具 |
|---|---|
| ✅ | `sync_status` `sync_submit` `sync_download` `sync_list_submissions` `sync_get_submission` |
| ❌ | 一切 `ljb_*`（远程执行）、`kb_*`（知识库检索与重建） |

> 工具名、action 与跨域边界的唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

两处最容易越界：

- **查重不属于本 Skill**：提交前先用 `/ask` 确认是不是重复知识。
- **下载后不需要重建索引**：`sync_download` 成功后由客户端内部调用索引重建（等价于
  `kb_reindex`），本 Skill 不再调 `kb_reindex`；要复查内容请用 `/ask`。

**审核与发布只在 center。** 控制端只能"看"和"交"，找不到发布入口是正常的。

## 版本语义 `V<major>.<minor>`

- 两段十进制整数，首个版本 `V1.0`；普通变更 minor 加 1（`V1.1 → V1.2`），不兼容变化
  major 加 1、minor 归零（`V1.9 → V2.0`）。
- **按字段数值比较**：`V1.10 > V1.9`，不要按字符串排序。
- 版本由 center 在发布事务里分配，客户端不能自选，版本永不重用。
- 数据库 `schema_version`、索引结构版本、WS/HTTP 协议版本**都不是**知识库版本。

| 字段 | 含义 |
|---|---|
| `local_version` | 本地受管镜像当前版本（没下载过是 `null`） |
| `applied_version` | center 记录的"本节点已应用"版本 |
| `center_latest` | center 最新已发布版本（不可达时为 `null`） |

## 五个工具

| 工具 | 必填 | 可选 | 用途 |
|---|---|---|---|
| `sync_status` | — | `node_id` | 唯一决策工具：版本、`update_available`、`uncommitted`、`can_download`、`blocked_reason`、`last_sync`、`pending_report` |
| `sync_submit` | `changes` | `node_id`、`base_version`、`summary` | 创建提交，进入审核队列 |
| `sync_download` | — | `node_id`、`version`、`mode`、`discard_uncommitted`、`discard_reason` | 过门禁后下载并原子切换镜像 |
| `sync_list_submissions` | — | `status`（默认 `pending`）、`limit`（默认 50，1~200）、`cursor` | 只列**本节点**提交 |
| `sync_get_submission` | `submission_id` | `paths`、`max_bytes`（默认 65536，上限 10 MiB） | 提交元数据 + 本地 diff |

`sync_status` 允许离线：center 不可达时不报错，返回 `center_latest=null`、
`update_available=null`、`can_download=false`、`blocked_reason="center_unreachable"`，
并在 `warnings` 里带 `E_KB_SYNC_UNAVAILABLE`。本地检索不受影响。

`blocked_reason` 只有四个值，**优先级固定**：
`center_unreachable` > `uncommitted_changes` > `already_latest` > `null`。直接读它，
不要自己组合判断。

`sync_list_submissions` 不接受 `scope` 参数（传了报 `E_INVALID_PARAMS`），作用域永远是本节点。

## 第一步：先 `sync_status`，不要先下载

| `blocked_reason` | 含义 | 动作 |
|---|---|---|
| `center_unreachable` | 连不上 center，判断不了是否最新 | 说明网络问题；本地照常可用；稍后重试，**不要盲下载** |
| `uncommitted_changes` | 本地有未提交增量 | 先 `sync_submit`，成功后再 `sync_download` |
| `already_latest` | 本地已是 center 最新 | 结束；"内容没有"就是确实没有 |
| `null` | 门禁通过 | 可以 `sync_download` |

再看三个字段：`update_available`（`true/false`，`null` 表示不可达）、`can_download`
（等价于 `blocked_reason == null`）、`pending_report`（上次应用结果未上报，**不用手动补报**，
补报发生在下一次 `sync_download` 入口）。

**必须停下来问用户**：版本号或摘要带 `E2E` / 测试 / `test` 标记；本地与中心版本无法建立
对应关系；摘要涉及整批删除。

## 第二步：拉取（`sync_download`）

```text
sync_download()                 → 有本地镜像走增量，没有走全量
sync_download(version="V1.12")  → 指定版本
sync_download(mode="full")      → 强制全量
```

门禁顺序固定，**任一不通过就返回错误、不下载任何字节**：

1. **未提交增量**：`E_KB_UNCOMMITTED`，`details` 给 `count`/`added`/`modified`/`deleted`
   与 `paths_sample`。
2. **center 可达**：否则 `E_KB_SYNC_UNAVAILABLE`，本地镜像与索引继续可用。
3. **目标版本存在**：否则 `E_KB_VERSION_NOT_FOUND` + `details.available`。
4. **是否已最新**：本地已是目标版本 → 不下载，返回 `already_latest=true`。

**首次同步**：本地还没有镜像时工作区必须为空，否则每个文件都被算成新增，同样报
`E_KB_UNCOMMITTED`。第一次的正解通常是**先提交一次**。

成功返回 `version` / `from_version` / `mode`（`delta`\|`full`）/ `changed_files` /
`manifest_md5` / `applied` / `discarded` / `already_latest`：

- `applied=true`：镜像已原子切换、索引已重建；中途失败不会留下半个镜像；
  `already_latest=true` 不是错误。

## 第三步：提交（`sync_submit`）

```text
sync_submit(
  changes=[
    {"path": "知识库/硬件/N460板卡问题排查流程.md", "action": "modify", "content": "完整 Markdown 正文"},
    {"path": "知识库/硬件/旧笔记.md", "action": "delete"}
  ],
  base_version="V1.11",
  summary="补充 N460 报警无输出的排查步骤"
)
```

`changes` 元素规则（违反都报 `E_INVALID_PARAMS`，`delete` 的路径不存在报
`E_KB_PATH_MISSING`，`md5` 不符报 `E_KB_HASH_MISMATCH`）：

| 字段 | 规则 |
|---|---|
| `path` | 必填非空；同一次提交不能重复路径 |
| `action` | 只能是 `add` / `modify` / `delete` |
| `content` / `content_base64` | `add`/`modify` 必填且二选一；`delete` 不能带 |
| `md5` | 可选；给了就必须等于正文真实 MD5 |
| `dedupe_key` | 可选；给了必须与中心算出的值一致 |

- `base_version` 表示"我基于哪一版改的"，不传默认取当前镜像版本；中心据此判断冲突。
- 回执：`submission_id` / `status` / `file_count` / `files[]` / `duplicates[]` 等元数据，
  **不回显正文**。
- `duplicates` 只是提示（`{path, existing_submission_id}`），中心不合并、不改路径。

**`status=pending` 不等于发布。** 内容只在审核队列里，不在任何 `V1.x` 中，此时仍以本地
文件身份被检索到。对用户说"已提交，等待审核"，不要说"已同步到中心"。

**提交前必须确认是新知识**（用 `/ask`）：换 2~3 组近义词检索；比对标题与正文是否重合；
重合就写补充（`modify`）不新建（`add`）；图里的文字先转写进正文。

## 第四步：查看本节点提交

`sync_list_submissions(status="pending")` 与
`sync_get_submission(submission_id="sub-01JXXXX", paths=["知识库/…"], max_bytes=65536)`。

- `status` 四值：`pending` / `accepted` / `rejected` / `all`；返回 `items` /
  `next_cursor` / `pending_total`，翻页用 `next_cursor`。
- `sync_get_submission` 返回元数据 + `diff`（unified diff）+ `truncated`。
- **别人的提交和"不存在"返回同一个 `E_AUTH_FORBIDDEN`**，不要据此推断提交存在。

## `discard_uncommitted`：唯一豁免口

当且仅当**用户明确表示这些本地改动不需要进知识库**时才能用：

```text
sync_download(discard_uncommitted=true, discard_reason="用户确认这些是临时排查草稿")
```

- 两个参数必须同时出现，`discard_reason` 为 1~200 字；只给理由不给布尔值也会被拒。
- 语义是**放弃**，不是提交：基线被更新，这些路径不再算增量，也永不进入知识库；会写
  `state_dir/sync-audit.log` 并返回 `discarded: {count, paths_sample}`。
- 默认永远 `false`。**Agent 不得自行决定放弃用户的改动**，也不能替用户编理由。

## 失败处理表

| 错误码 | 原因 | 动作 |
|---|---|---|
| `E_KB_UNCOMMITTED` | 有未提交增量（或首次同步时工作区非空） | 先 `sync_submit`；或由用户明确决定放弃 |
| `E_KB_SYNC_UNAVAILABLE` | center 不可达 / 下载中断 | 本地仍可用；稍后重试，别删本地状态 |
| `E_KB_VERSION_NOT_FOUND` | 目标版本不存在，或 center 尚无发布 | 看 `details.available`，别自己拼版本号 |
| `E_KB_HASH_MISMATCH` | 声明的 `md5` 与正文不符，或下载包校验失败 | 去掉自报 `md5` 让工具自动算；下载失败重试一次 |
| `E_KB_PATH_MISSING` | `delete` 的路径不在 `base_version` 清单里 | 核对版本；改为 `add`/`modify` 或修正路径 |
| `E_PAYLOAD_TOO_LARGE` | 单文件或请求体超上限 | 拆分文件；二进制先确认大小 |
| `E_INVALID_PARAMS` | `changes` 形状错、重复路径、`action` 非法、`delete` 带正文、`discard_reason` 缺失、传了 `scope` | 按 `details.field` / `hint` 改 |
| `E_NOT_FOUND` / `E_AUTH_FORBIDDEN` | 资源不存在 / 读了别人的提交 | 用 `sync_list_submissions` 找真实 id；不要换 id 试探 |
| `E_AUTH_UNAUTHORIZED` / `E_UNAVAILABLE` | 凭据无效 / center 5xx | 重配凭据；稍后重试，期间不要重复提交 |
| `E_INTERNAL` | 控制端内部异常（索引重建失败不影响镜像切换） | 记 `request_id` 上报；下次下载会修 |

## 一致性检查（什么时候打扰用户）

```text
sync_status()
├─ blocked_reason = null       → "中心有新版 V1.12，是否拉取？"
├─ uncommitted_changes         → "本地有 3 处改动未提交，是否提交？"
└─ 其余                        → 不提示，用户不问就不提
```

## 边界

- **不发布、不审核、不改别人的提交**：client 没有这些入口；不提交凭据与完整对话。
- **不查知识库、不重建索引**：分别属于 `/ask` 与客户端内部逻辑。
- **不自动提交、不自动下载、不自动放弃改动**：三者都需要用户明确同意。
- **不把 `pending` 说成"已发布"**，不把 `duplicates` 说成"已去重"。

---

## 任务

$ARGUMENTS
