---
name: ask
description: 用 7 个 kb_* 工具离线检索本地知识库（搜索、大纲、读原文、反链、体检、抽取、重建索引）；不联网，零命中先看 sync_status。
---

# 本地知识库检索（ask）

`kb_*` 的 7 个工具全部只读本地两个区域：**本地工作区**（用户与 Agent 正在维护的笔记）
和 **center 受管镜像**（已发布版本的只读缓存）。检索结果带 `origin=local|center`，
同路径冲突时 local 优先并标 `conflict=true`。

**硬约束：`kb_*` 全程零网络。** 不发起 DNS、TCP、HTTP 请求，不读取远端数据，也不接受
`auto_sync` / `sync` / `refresh` 之类的参数。唯一例外是 `kb_extract` 抓取用户指定的
外部 URL，目标不是 center。

## 七个工具

| 工具 | 用途 | 关键返回 |
|---|---|---|
| `kb_search` | 全文检索，多词空格为 AND，`limit` 默认 10、上限 50 | `{keys, rows}` + `total/truncated/miss` |
| `kb_outline` | 按目录分组的本地大纲 | 文本 + `dirs[{path,files,origin}]` |
| `kb_read` | 读原文（含 frontmatter），`offset` / `max_lines` 分页 | 文本 + `returned_lines/total_lines/truncated` |
| `kb_backlinks` | 反链 / 出链，`direction=in|out|both` | `{keys, rows}` |
| `kb_status` | 本地体检：工作区与镜像版本、未提交计数、索引状态、文件数、图片断链数 | 只讲本地 |
| `kb_extract` | PDF/Word/PPT/HTML/URL 转 Markdown，不写文件 | 文本 + `source_type/bytes/truncated` |
| `kb_reindex` | 从当前工作区 + 当前受管镜像重建索引，**不接受版本参数** | 索引状态 |

`kb_read` 找不到文件时返回 `E_NOT_FOUND`，不会静默给空文本；`truncated=true` 时用
`offset` 继续读。`kb_status` 只给未提交**计数**，路径清单在 `sync_status`。

## 零命中：先 `sync_status`，不要直接下载

不命中是正常结果，不是错误，更不能触发同步。`miss` 的 `next` 固定为 `["sync_status"]`：

```json
{"scope": "local", "local_version": "V1.3", "next": ["sync_status"], "reason": "no_local_match"}
```

按下面顺序处理：

1. 看 `miss.reason`：
   - `no_local_match`：本地确实没有；需要中心视角时调用一次 `sync_status`。
   - `empty_index`：确认工作区或受管镜像里有 Markdown 文件。
   - `index_missing`：调用 `kb_reindex`，不要重装整个包。
2. 调用 `sync_status`，看 `center_latest`、`update_available`、`uncommitted` 与
   `blocked_reason`。
3. **有本地未提交改动时，必须先 `sync_submit`，成功后才 `sync_download`。** 拉取会替换
   整个受管镜像；在旧基线上重放未提交增量会丢内容或撞版本冲突。
4. `sync_download` 成功后重新调用原来的 `kb_*` 工具。

提交成功不等于进入版本：`sync_submit` 返回 `pending` 时内容只在审核队列里，不在任何
`V1.x` 已发布版本中；此时检索仍以 `origin=local` 命中。对用户要说「已提交，等待审核」，
不要说「已同步到中心」。

`discard_uncommitted` 只在用户明确表示这些改动不需要进知识库时使用；Agent 不得自行
放弃用户的改动。

## 常见错误

- `E_KB_UNCOMMITTED`：本地有未提交增量。先提交，或按用户明确指示带 `discard_reason` 放弃。
- `E_KB_SYNC_UNAVAILABLE`：center 不可达；本地镜像与索引继续可用，稍后重试。
- `E_KB_VERSION_NOT_FOUND`：指定的 `V1.x` 不存在，按 `details.available` 选择。
- `E_EXTRACT_UNSUPPORTED` / `E_EXTRACT_FAILED`：`kb_extract` 不支持该格式或解析失败，
  不要循环重试同一份坏文件。

完整流向见 `_shared/knowledge-flow.md`。
