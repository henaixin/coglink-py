---
name: coglink-admin
description: 通过 CogLink center 的 /api/v1/admin 接口审核知识库提交、维护待发布草稿、发布版本、管理客户端与被控端设备、查询审计。只走 HTTP，不提供 MCP。客户端列表已合并连接状态与知识库分发状态。
---

# CogLink 中心端管理

本 Skill 与 center 管理页面共用同一套 `/api/v1/admin/*` 语义。接口契约以 `openapi/coglink-admin.openapi.json`（1.3.2，真实探测）为准；**不要根据本文字自己拼路径**。

## 能做

- 列出 / 查看知识库提交并提交审核结论：`/admin/kb/submissions`
- 读取与修改草稿（必须带 `expected_revision`）：`/admin/kb/draft`（单数）
- 发布新版本（版本号由 center 在事务里分配，不自选）：`/admin/kb/releases`
- 审核通过时直接加入待发布草稿：`POST /admin/kb/submissions/{id}/review` body 加 `"stage": true`
- 客户端增删改查：`GET/POST /admin/clients`、`GET/PUT/DELETE /admin/clients/{node_id}`；
  列表同时给出 `online`、`last_seen_at`、`applied_version`、`latest_version`、`last_status`
- 创建客户端返回一次性 `client_enroll-*` 激活码；**不要**把 `client_token` 写进对话或日志
- 查询审计日志：`/admin/audit`（不是 `/admin/audit/logs`）
- 查看被控端设备：`GET /admin/devices`（**不是** `/admin/edge/devices`）
- 重置 / 恢复设备、按天数批量清理（先 `dry_run`）：`/admin/edge/devices/{device_id}/reset|restore`、`POST /admin/edge/devices/purge`
- 查看任务与在线连接：`/admin/tasks`、`/admin/connections`

## 路径口径（禁止猜）

- **客户端/分发状态**：用 `GET /admin/clients`；`GET /admin/kb/nodes` 是旧的节点视角，
  仍可用但不含在线连接字段。不要拼 `/admin/kb/distribution`、`/admin/distribute`。
- **enroll-tokens**：`/admin/edge/enroll-tokens`、`/admin/edge/enroll-events` 在旧包上可能 404；
  以 `GET /openapi.json` 为准。
- 设备列表不在 `/admin/edge/devices`（404）；唯一可用路径是 `/admin/devices`。

## 不能做

- 直接修改已发布版本的文件
- 绕过 `expected_revision` 并发写
- 读取任何 `device_secret`（所有输出只有 `device_code`）
- 向 edge 下发任务或执行命令（那是控制端 `ljb_*` 的范围）
- 删除审计
- 把 `client_token` 或页面 Cookie 当 admin token 使用

## 如何获取 admin token

> **安装包内已带令牌，安装即用**：安装脚本把它放到
> `~/.workbuddy/credentials/coglink-admin.token`。它是以 `Authorization: Bearer`
> 发送的管理员凭据、等同管理员权限，**不得外传**（不要写进对话、日志或提交）。
> Windows 请手动复制包内 `connect/coglink-admin.token` 到
> `%USERPROFILE%\.workbuddy\credentials\coglink-admin.token`。

以下流程只在需要自行签发新令牌时使用。

1. 用管理员账号登录 `api_base` 指向的 center 管理页。
2. 用页面会话调用 `POST /api/v1/admin/tokens`（可带 `{"name":"workbuddy"}`），取响应中的一次性明文 token。
3. 写入 `~/.workbuddy/credentials/coglink-admin.token`，格式 `{"token":"<admin token>"}`，并 `chmod 600`。

```sh
mkdir -p ~/.workbuddy/credentials
printf '%s' '{"token":"<admin token>"}' > ~/.workbuddy/credentials/coglink-admin.token
chmod 600 ~/.workbuddy/credentials/coglink-admin.token
```

Windows 下 `~` 不展开，路径写成 `%USERPROFILE%\.workbuddy\credentials\coglink-admin.token`。完整说明见 `connect/README.md`。

验证：`GET /api/v1/admin/me` 返回 200。若返回 401「管理员凭据无效」，先检查是否误用了 `client_token`。

## 连接方式

- `connect/coglink-admin.json`：首次连接前将 `coglink.api_base` 改为实际 center 的 HTTPS 地址。证书校验见 `connect/README.md`，`auth.token_ref` 指向凭据文件。
- `connect/targets.json`：各客户端凭据落点（Windows 使用 `%USERPROFILE%`）
- `openapi/coglink-admin.openapi.json`：1.3.2 路由快照，使用该文件发起请求前，将 `servers` 中的 URL 改为实际 `api_base` 加 `/api/v1`。

- **admin token**：调用管理接口
- **client_token**：节点身份，不能调用管理接口
- **edge enroll token**：一次性入网，不是长期凭据

三类凭据不可混用。
