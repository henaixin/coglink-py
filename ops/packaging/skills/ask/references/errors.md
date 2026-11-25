# Ask 决策分支与错误处理

> 工具参数见 [`tools.md`](tools.md)；入口与来源纪律见 [`../SKILL.md`](../SKILL.md)。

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

## 完整错误表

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

## 零命中原因

| `miss.reason` | 实际含义 | 动作 |
|---|---|---|
| `index_missing` | 索引不存在 | 重建索引后重查（本地操作，不联网） |
| `empty_index` | 索引在但零文档 | 检查工作区路径与忽略文件，确认真有 Markdown |
| `no_local_match` | 索引正常，就是没匹配 | 换词再查；仍没有就如实说"本地没有" |
| 读取报 `E_NOT_FOUND` | 路径不在工作区也不在镜像 | 用检索反查真实路径，别自己拼路径 |

`miss.next` 里"去看同步状态"是给上层的**建议**，不是让你直接去写或拉。

## 检索不到时怎么说

说"我用这些关键词没检索到：X、Y、Z"，而不是"知识库里没有"；不编造笔记标题、路径或
引用；不把网络内容说成"知识库里的经验"；不因为用户催就给未经检索的结论。
