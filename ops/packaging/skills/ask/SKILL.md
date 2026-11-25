---
name: ask
description: 以「知识库优先」方式回答问题：先查本地知识库索引，资料不足再查本地文件；仅当用户明确允许时才做网络核验，并在回答里区分来源。当用户输入 /ask、问公司内部系统、问已排查过的故障、要求核实资料时使用。CogLink MCP 只允许调用 kb_* 只读工具；宿主机 web_search/web_fetch 不是 CogLink MCP 工具，也不得借此调用 ljb_/sync_。
---

# /ask 知识库优先问答

```text
/ask CRIP 平台服务运行中没有产生报警怎么排查
```

## 工具边界（硬约束）

| CogLink MCP | 工具 |
|---|---|
| ✅ | `kb_status` `kb_search` `kb_outline` `kb_read` `kb_backlinks` `kb_extract` `kb_reindex` |
| ❌ | 一切 `ljb_*`（远程执行）、`sync_*`（同步） |

**宿主机 `web_search` / `web_fetch` 不是 CogLink MCP 工具**，不在 17 工具内。只有用户明确
允许网络核验时才可用，并且必须标注来源、发布日期与检索日期。不得用网络绕过知识库，
也不得借网络核验之名调用 `ljb_*` / `sync_*`。

> 工具名、action 与跨域边界的唯一权威清单：[`_shared/tool-contract.md`](../_shared/tool-contract.md)。

两处最容易越界，先说清：

- **零命中时工具给出 `miss.next = ["sync_status"]`，那是提示，不是调用许可。** 要看中心
  有没有新版本，明确告诉用户："这一步要查中心版本，请用 `/sync-data`。"
- **要现场验证**时同样只说："这一步需要远程执行，请用 `/remote`。"

**准备调 `ljb_*` 或 `sync_*` 时立即停止。** 那是事故级越界。

## 七个工具

| 工具 | 必填 | 可选 | 返回要点 |
|---|---|---|---|
| `kb_status` | — | — | 工作区文件数、镜像版本、索引状态、未提交计数、断链图数、`warnings` |
| `kb_search` | `query` | `limit`（默认 10，1~50） | `{keys, rows}` + `total/truncated`，零命中带 `miss` |
| `kb_outline` | — | — | 大纲文本 + `dirs[{path,files,origin}]` |
| `kb_read` | `path` | `offset`（默认 0）、`max_lines`（默认 200，0 = 读到底） | 原文 + `returned_lines/total_lines/truncated` |
| `kb_backlinks` | `name` | `direction`（`in`/`out`/`both`，默认 `in`） | `{keys, rows}`，行是 `[path, line, origin]` |
| `kb_extract` | `source` | — | Markdown 文本 + `source_type/bytes/truncated` |
| `kb_reindex` | — | — | `status/version/markdown_files/links/index_schema` |

检索同时覆盖两个区域：**本地工作区**（用户在改的笔记，`origin=local`）与
**center 受管镜像**（已发布版本的只读缓存，`origin=center`）。同路径两边都有时本地优先，
冲突写进 `warnings`（不扩 `keys`，五列是固定契约）。

## 检索顺序（不许跳步）

```text
① kb_status（索引可用吗？镜像哪一版？）
   ↓
② kb_search（换 2~3 组关键词）
   ↓ 不足
③ kb_outline / kb_backlinks / 再检索收窄
   ↓ 仍不足
④ 本地文件兜底 → ⑤ 网络核验（仅用户明确允许） → ⑥ 标注"推断"
```

**"查不到"不等于"没有"。** 索引是关键词匹配（FTS5），措辞不同就搜不到；
换词、近义词、近似标题各试一次再下结论。

**网络核验是宿主机能力，不是 CogLink MCP 工具**；用户没有明确允许就不上网。

## 第一步：确认索引可用

```text
kb_status()
```

只看四件事：`index.ready` 与 `index.documents`（索引可用性）、`mirror.version`（回答时
注明依据哪一版）、`uncommitted.count`（有未提交改动，只报数不提交）、
`images.broken`（部分图读不到，要提醒）。`warnings` 原样转述。

## 第二步：`kb_search`

- 关键词取 1~3 个高价值词，不要整句；中文双字词可直接搜；空格 = **AND**，先宽后窄。
- `keys` 固定五列：`path/title/tags/score/origin`。

```json
{"keys": ["path", "title", "tags", "score", "origin"],
 "rows": [["知识库/硬件/N460板卡问题排查流程.md", "N460 板卡问题排查流程", "硬件 板卡", 4.7412, "local"]]}
```

- `score` 由 BM25 折算，**正数、越大越相关**，别按字符串或绝对值排序。
- `rows[][0]` 就是 `kb_read` 的 `path`。零命中给 `rows: []` 加
  `miss{scope, local_version, next, reason}`，那是**正常结果**，不是错误。
- `total` / `truncated` 在 `structuredContent`；`truncated=true` 时先收窄关键词再翻页。

## 第三步：读正文（不能只看标题）

```text
kb_read("知识库/硬件/N460板卡问题排查流程.md")
```

标题命中不等于正文回答了问题。**必须打开正文确认**，否则会把"相似但版本不同"的方案
当答案。`truncated=true` → 用 `offset = 上次 offset + returned_lines` 继续；
`max_lines=0` 读到底（大文件慎用）。文件不存在返回 `E_NOT_FOUND`，不会给空文本。

## 第四步：补上下文

```text
kb_outline()                                   → 看结构，判断该去哪个目录
kb_backlinks(name="知识库/xxx/某笔记.md")       → 谁引用了它
kb_backlinks(name="某笔记", direction="out")    → 它引用了谁
```

- 只识别 `[[wikilink]]`。Markdown 链接 `[文字](path.md)`、图片 `![](...)` **不算**反链，
  查不到是正常的，不要说"没有关联"。
- `name` 接受完整路径、去后缀路径或文件名，**大小写敏感**，别名只做原样匹配。
- `direction="out"` 时，返回行第一列是**链接目标**，不是来源文件。

## 第五步：格式转换

| 输入 | 支持情况 |
|---|---|
| 本地 `.md` `.txt` `.html` `.htm` `.pdf` `.docx` `.pptx` | 支持，单文件上限 20 MiB |
| `http://` / `https://` URL | 支持，10 秒超时、10 MiB 上限 |
| 其他协议（`file://` `ftp://`） | 直接拒绝（`E_EXTRACT_UNSUPPORTED`） |

**不写文件、不入库**，只把内容当文本返回；输出超 64 KiB 截断。
加密 PDF 会报 `encrypted`；扫描版 PDF 没有文字层，会失败或返回空文本——
**不要硬试**，直接说明"需要 OCR"。

## 决策分支

| 情况 | 判断 | 动作 |
|---|---|---|
| 命中且正文回答了问题 | 可直接用 | 回答注明依据的版本与路径 |
| 命中但正文没回答问题 | 标题撞词 | 换词、`kb_outline` 定位、`kb_backlinks` 找上下游 |
| 零命中 `no_local_match` | 本地确实没有 | 换 2~3 组词仍没有 → 如实说"本地没有" → 建议 `/sync-data` |
| `index_missing` | 索引不存在 | `kb_reindex` 后重查，别重装包 |
| `empty_index` | 索引在但零文档 | 确认工作区/镜像有 Markdown，检查 `knowledge.workspace` |
| 路径对却 `E_NOT_FOUND` | 不在工作区也不在镜像 | 用 `kb_search` 反查真实路径，不要自己拼路径重试 |
| local 与 center 同路径冲突 | 两条都命中并带 `warnings` | 以 local 为准，说明"中心版本可能不同" |
| 正文只有 `![](...)` 没有文字 | 入库时没 OCR | 说"这张图我读不到"，不猜，建议补 OCR 后重提 |

## 失败处理表

| 错误码 / 现象 | 原因 | 动作 |
|---|---|---|
| `E_INVALID_PARAMS` | `query` 空或超 500、`limit` 越界、`offset` 为负、`name` 超 200、`direction` 取值错 | 按 `hint` 改参数 |
| `E_NOT_FOUND` | 工作区与镜像都没有这个文档 | 用 `kb_search` 确认路径；`details.next` 指向同步，但那是别的 Skill 的事 |
| `E_INVALID_PATH` | 路径非法，或 `kb_reindex` 时工作区不存在 | 修路径或 `knowledge.workspace`；不要用 `..` 跳出工作区 |
| `E_INTERNAL`（`reason=invalid_utf8`） | 文档不是合法 UTF-8 | 告知编码问题，别反复重读同一文件 |
| `E_EXTRACT_UNSUPPORTED` | 扩展名或协议不支持 | 请用户转成 Markdown 或 PDF |
| `E_EXTRACT_FAILED` | `not_found` / `read_failed` / `parse_failed` / `decode` / `http_status` / `fetch_failed` / `timeout` / `content_type` / `encrypted` | 按 `reason` 处理，**不循环重试坏文件** |
| `E_PAYLOAD_TOO_LARGE` | 文件超 20 MiB | 拆分或压缩，别绕过上限 |
| `E_KB_INDEX_CORRUPT` | 索引损坏 | `kb_reindex` 重建；仍失败再查 `state_dir` |
| `kb_status` 提示工作区不可读 | 路径错或权限不足 | 修配置或权限；镜像部分仍可只读检索 |

## 回答时区分来源

必须标清四类：**知识库镜像**（注明版本，如 `V1.3`）、**本地工作区**（给路径）、
**网络资料**（仅在用户明确允许网络核验时；标题 + URL + 发布日期 + 检索日期）、
**推断**（明确写"以下为推断"）。

**不要用模型的固有知识冒充检索结果。** 时效性内容（版本、配置项、接口字段）尤其要注明
依据的时间。

## 检索不到时怎么说

说"我用这些关键词没检索到：X、Y、Z"，而不是"知识库里没有"；不编造笔记标题、路径或
引用；不把网络内容说成"知识库里的经验"；不因为用户催就给未经检索的结论。

## 敏感信息

检索结果里的 `password=`、`token=`、`secret=`、`api_key=`、`cookie=` 等值，回答中
遮盖为 `******`；不把凭据、密钥、完整对话原文写进任何笔记；引用配置片段先删真实凭据。

## 回写不归本 Skill

`kb_*` 七个工具**全部只读**，没有写笔记的入口。要沉淀经验：

1. 在对话里整理成结构化笔记（现象 / 根因 / 证据 / 复现 / 结论）；
2. 明确说："这需要提交到知识库，请用 `/sync-data`"；
3. 提交前先查重，同主题写**补充**；图里的文字必须先转写进正文。

## 边界

- 不覆盖、删除、批量移动既有笔记；不写入未经核实的推断；不触发远程执行与同步。
- `kb_reindex` 只从本地工作区与当前镜像重建，**不会**去 center 拉新版本。
- 不手工改 `index.db`；索引坏了就重建。
- 不用网络绕过知识库；未获用户明确许可不做网络核验；`web_search` / `web_fetch`
  不是 CogLink MCP 工具。

---

## 问题

$ARGUMENTS
