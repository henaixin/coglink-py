# Ask 工具详解

> 入口、来源纪律与硬边界见 [`../SKILL.md`](../SKILL.md)；错误处理见 [`errors.md`](errors.md)。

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

## 回答与回写边界

- `kb_reindex` 只从本地工作区与当前镜像重建，**不会**去 center 拉新版本。
- `kb_*` 七个工具全部只读，没有写笔记入口；提交请用 `/sync-data`。
- 检索结果里的凭据与密钥按入口的脱敏规则处理。
