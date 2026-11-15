# 同步流（client 口径）

本文件描述控制端与 center 的知识库版本同步。所有动作都在 client 侧，经由 MCP 工具完成；
**审核与发布只在 center**，本文件不描述任何管理端写操作。

```text
sync_status
   │  返回 local_version / applied_version / center_latest / update_available
   │       uncommitted / can_download / blocked_reason
   │
   ├─ blocked_reason = null                  → sync_download
   ├─ blocked_reason = uncommitted_changes   → sync_submit → sync_download
   ├─ blocked_reason = already_latest        → 结束（本地确实没有新内容）
   └─ blocked_reason = center_unreachable    → 稍后重试；本地检索照常可用

sync_submit(changes) ── 成功后更新提交基线；回执 status=pending 表示进入审核队列
sync_download(...)   ── 门禁通过后下载、校验、原子切换受管镜像
```

## 版本

- 只用 `V<major>.<minor>`：`V1.0` 起步，minor 递增，major 在不兼容变化时递增。
- 数值比较：`V1.10 > V1.9`；版本由 center 发布事务分配，客户端不能自选、不能重用。
- 数据库结构版本、索引版本、WS/HTTP 协议版本都不是知识库 `V1.x`。

## 门禁与豁免

`sync_download` 按顺序检查：未提交增量 → center 可达 → 目标版本存在 → 是否已最新。
任一不通过即返回错误且**不下载任何字节**。

- 有未提交增量：`E_KB_UNCOMMITTED`，`details` 给出 `added/modified/deleted` 与
  `paths_sample`；先 `sync_submit`。
- 唯一豁免口：`discard_uncommitted=true` + `discard_reason`（1..200 字），仅在用户明确
  表示这些改动不需要进知识库时使用；会写 `state_dir/sync-audit.log`，默认永不开启。
- `sync_submit` 与 `sync_download` 共用互斥锁，同一 local-client 同时最多一个同步。
- 下载成功后的 applied 上报由客户端内部完成；失败进入待补报，由 `sync_status` 展示。
