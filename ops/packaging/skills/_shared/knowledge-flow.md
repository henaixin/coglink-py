# 知识流（client 口径）

本文件描述控制端检索知识库的完整闭环。所有动作都在 client 侧，经由 MCP 工具完成；
**不经过 center 的管理接口**，也不描述审核/发布。

```text
kb_search / kb_outline / kb_read / kb_backlinks
        │
        ├─ 命中 → 直接使用结果（origin=local|center）
        │
        └─ 零命中 → 读 structuredContent.miss
                     │
                     ├─ index_missing → kb_reindex → 重查
                     ├─ empty_index  → 确认工作区/镜像有文件 → 重查
                     └─ no_local_match → sync_status
                                          │
                                          ├─ already_latest        → 本地确实没有
                                          ├─ center_unreachable    → 稍后重试，本地检索照常
                                          ├─ uncommitted_changes   → sync_submit → sync_download
                                          └─ 可直接下载             → sync_download
                                                                       │
                                                                       └→ 重查 kb_*
```

## 边界

- 7 个 `kb_*` 工具**永不联网**，也不产生 `sync` 字段；同步元数据只由 `sync_*` 返回。
- 零命中不是错误；不得自动触发同步，也不得建议直接 `sync_download`。
- 拉取会替换整个受管镜像；有本地未提交增量时先提交，否则会丢内容或撞版本冲突。
- `sync_submit` 返回 `pending` 只表示进入审核队列，不代表已发布。
- `kb_read` 找不到文件返回 `E_NOT_FOUND`，不返回空文本；分页状态只在 `structuredContent`。
- `kb_status` 是本地体检，只给未提交计数；路径清单与 `can_download` 在 `sync_status`。
