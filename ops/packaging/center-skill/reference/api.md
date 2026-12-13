# CogLink Admin API 速查

基址：`http://center.example.com:10080`，全部走 `/api/v1/admin/*`。
写操作需要 `X-CSRF-Token`（`login` 返回，助手脚本自动带）。

## 会话与令牌

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/admin/session` | 登录，返回 `csrf_token` 并下发 cookie |
| DELETE | `/api/v1/admin/session` | 注销 |
| GET | `/api/v1/admin/me` | 当前身份 |
| GET/POST | `/api/v1/admin/tokens` | 列/建管理员令牌 |
| DELETE | `/api/v1/admin/tokens/{id}` | 撤销令牌 |

## 概览 / 任务 / 连接

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/admin/overview` | 任务、设备、连接、配额汇总 |
| GET | `/api/v1/admin/tasks?limit=&offset=&status=` | 任务列表 |
| GET | `/api/v1/admin/tasks/{id}` | 任务详情（含结果、错误码） |
| POST | `/api/v1/admin/tasks/{id}/cancel` | 取消 |
| GET | `/api/v1/admin/connections` | 活跃会话 |
| POST | `/api/v1/admin/connections/{id}/close` | 断开会话 |

## 被控端（edge）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/admin/edge/devices?sort=&limit=` | 设备列表（只有 `device_code`） |
| POST | `/api/v1/admin/edge/devices/{id}/reset` | 作废身份（edge 需删 device.json 重登记） |
| POST | `/api/v1/admin/edge/devices/{id}/restore` | 恢复 |
| POST | `/api/v1/admin/edge/devices/purge` | 批量清理，**先 `{"dry_run":true}`** |

## 知识库

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/admin/kb/draft` | 草稿（含 `revision`） |
| PUT | `/api/v1/admin/kb/draft/files/{path}` | 写文件，body 必须带 `expected_revision` |
| DELETE | `/api/v1/admin/kb/draft/files/{path}` | 删文件，同样带 `expected_revision` |
| POST | `/api/v1/admin/kb/releases` | 发布（版本号由 center 分配） |
| GET | `/api/v1/admin/kb/releases/{version}` | 版本详情 |
| GET | `/api/v1/admin/kb/releases/{version}/diff` | 版本差异 |
| GET | `/api/v1/admin/kb/documents/{path}` | 读已发布文档 |
| GET | `/api/v1/admin/kb/search?q=` | center 侧检索 |
| GET | `/api/v1/admin/kb/submissions?status=` | 提交列表 |
| POST | `/api/v1/admin/kb/submissions/{id}/review` | 审核 `{"decision":"approve"\|"reject","comment":""}` |
| POST | `/api/v1/admin/kb/submissions/{id}/apply-to-draft` | 应用到草稿 |
| GET/POST | `/api/v1/admin/kb/nodes` | 节点列表 / 新建（返回一次性 `client_token`） |
| DELETE | `/api/v1/admin/kb/nodes/{node_id}` | 停用节点并撤销令牌 |

## 审计

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/admin/audit?limit=&offset=&action=` | 审计日志（不可删） |

## 错误形状

```json
{"error": {"code": "E_...", "message": "...", "retryable": false, "source": "center", "hint": "..."}}
```
