---
name: sync-data
description: 用 5 个 sync_* 工具查看 V1.x 版本、提交本地改动、按门禁拉取新版本；含未提交门禁与 discard_uncommitted 的唯一豁免口。
---

# 中心版本同步（sync-data）

`sync_*` 走 center 的 `/api/v1/kb/*`，用控制端唯一的 `client_token` 认证。控制端只能
「看」和「交」，**审核与发布只在 center**——不要尝试在工具面找审核/发布入口。

## `V<major>.<minor>` 版本语义

- 格式固定为 `V<major>.<minor>`，两段十进制整数，首个版本 `V1.0`。
- 普通内容新增/修改/删除时 minor 加 1（`V1.1 → V1.2`）；快照格式或同步语义不兼容时
  major 加 1、minor 归零（`V1.9 → V2.0`）。
- **按字段数值比较**：`V1.10 > V1.9`，不要按字符串排序。
- 版本由 center 在发布事务内分配，客户端不能自选；版本永不重用。
- 不要把数据库 `schema_version`、索引结构版本、WS 协议版本或 HTTP API 版本误当成
  知识库 `V1.x`——它们是互相独立的版本线。

## 五个工具

| 工具 | 必填 | 用途 |
|---|---|---|
| `sync_status` | 无 | 决策工具：本地/已应用/center 最新版本、`update_available`、`uncommitted`、`can_download`、`blocked_reason`、最近同步、待补报 |
| `sync_submit` | `changes` | 创建提交；成功后更新本地提交基线；回执含 id/status/file_count/files/duplicates，不回显正文 |
| `sync_download` | 无 | 门禁通过后下载校验，原子切换受管镜像；返回版本、delta/full、变更数、`manifest_md5` |
| `sync_list_submissions` | 无 | 只列**本节点**提交；`all` 才返回全部状态，另给 `pending_total` |
| `sync_get_submission` | `submission_id` | 提交元数据 + 指定文件 diff；按 `max_bytes` 截断 |

`sync_status` 允许离线：center 不可达时不失败，返回 `center_latest=null`、
`update_available=null`、`blocked_reason="center_unreachable"`，并带
`E_KB_SYNC_UNAVAILABLE` warning。本地检索不受影响。

`blocked_reason` 只有四个值：`null` / `uncommitted_changes` / `already_latest` /
`center_unreachable`。不要自己组合判断。

## 未提交门禁：先提交，后拉取

顺序不可交换：

```text
sync_status → （有未提交增量则 sync_submit）→ sync_download → kb_* 重查
```

`sync_download` 按顺序检查，任一不通过即返回错误、**不下载任何字节**：

1. 工作区快照与上次成功提交的基线比对，有未提交增量且未显式放弃 →
   `E_KB_UNCOMMITTED`（`retryable=true`，`details` 给 added/modified/deleted 与 `paths_sample`）。
2. center 可达；否则 `E_KB_SYNC_UNAVAILABLE`，本地镜像与索引继续可用。
3. 目标版本存在；否则 `E_KB_VERSION_NOT_FOUND` + `details.available`。
4. 本地镜像已是目标版本 → `already_latest`，不下载。

`sync_submit` 成功不等于进入版本：返回 `pending` 时只在审核队列，不在任何 `V1.x` 里；
此时内容仍以 `origin=local` 命中。对用户说「已提交，等待审核」。

`sync_submit` 与 `sync_download` 共用同一把互斥锁：同一 local-client 同时最多一个同步，
并发调用等待同一任务结果，不得并发下载。

## `discard_uncommitted`：唯一豁免口

当且仅当**用户明确表示这些本地改动不需要进知识库**时，才可放弃：

```text
sync_download(discard_uncommitted=true, discard_reason="用户确认这些是临时排查草稿")
```

- `discard_uncommitted` 与 `discard_reason` 必须同时出现；`discard_reason` 为 1..200 字，
  缺失按 `E_INVALID_PARAMS` 拒绝。
- 语义是**放弃**，不是提交：这些路径的基线被更新，不再算未提交增量，也永不进入提交。
- 必须在 `state_dir/sync-audit.log` 留痕（时间、理由、文件清单与 MD5）。
- 返回带 `discarded: {count, paths_sample}`，让调用方看见代价。
- 默认值永远是 `false`，没有全局开关。**Agent 不得自行决定放弃用户的改动。**

完整流向见 `_shared/sync-flow.md`。
