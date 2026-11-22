---
name: coglink-admin
description: 通过 CogLink center 的 /api/v1/admin 接口审核知识库提交、维护草稿、发布版本、查询审计与查看被控端设备。只走 HTTP，不提供 MCP。查看分发与 enroll-tokens 当前无可用接口，禁止自行拼路径。
---

# CogLink 中心端管理

本 Skill 与 center 管理页面共用同一套 `/api/v1/admin/*` 语义。接口契约以 `openapi/coglink-admin.openapi.json`（1.3.2，真实探测）为准；**不要根据本文字自己拼路径**。

## 能做

- 列出 / 查看知识库提交并提交审核结论：`/admin/kb/submissions`
- 读取与修改草稿（必须带 `expected_revision`）：`/admin/kb/draft`（单数）
- 发布新版本（版本号由 center 在事务里分配，不自选）：`/admin/kb/releases`
- 查询审计日志：`/admin/audit`（不是 `/admin/audit/logs`）
- 查看被控端设备：`GET /admin/devices`（**不是** `/admin/edge/devices`）
- 重置 / 恢复设备、按天数批量清理（先 `dry_run`）：`/admin/edge/devices/{device_id}/reset|restore`、`POST /admin/edge/devices/purge`
- 查看任务与在线连接：`/admin/tasks`、`/admin/connections`

## 当前不可用（禁止猜路径）

- **查看分发**：当前 center 没有独立的分布查询接口。`/admin/kb/distribution`、`/admin/kb/distributions`、`/admin/distribute` 均实测 404；`GET /admin/kb/nodes` 只提供节点状态，不等同于分发明细。需要分发明细时明确告知用户「接口未实现」，不要尝试其它路径。
- **enroll-tokens**：`/admin/edge/enroll-tokens`、`/admin/edge/enroll-events` 实测 404。入网令牌请走管理页，不要用 agent 调接口。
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

1. 用管理员账号登录 `https://8.160.112.188:10083` 管理页。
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

- `connect/coglink-admin.json`：`api_base` 为 `https://8.160.112.188:10083`，`auth.token_ref` 指向凭据文件
- `connect/targets.json`：各客户端凭据落点（Windows 使用 `%USERPROFILE%`）
- `openapi/coglink-admin.openapi.json`：1.3.2 真实路由快照，`servers` 已填真实地址

- **admin token**：调用管理接口
- **client_token**：节点身份，不能调用管理接口
- **edge enroll token**：一次性入网，不是长期凭据

三类凭据不可混用。
