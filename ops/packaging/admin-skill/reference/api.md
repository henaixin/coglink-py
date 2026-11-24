# CogLink Admin API 速查

基址与版本来自 `../../admin.yaml`：

- `center.api_base`：含 scheme、主机与端口；
- `center.api_version`：当前为 `v1`。

下表路径省略 `/api/<api_version>` 前缀；认证头为
`Authorization: Bearer <credentials.admin_token>`，TLS 使用 `center.ca_pem`。

## 身份与令牌

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/me` | 当前身份 |
| GET/POST | `/admin/tokens` | 列/建管理员令牌 |
| DELETE | `/admin/tokens/{id}` | 撤销令牌 |

## 概览 / 任务 / 连接

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/overview` | 任务、设备、连接、配额汇总 |
| GET | `/admin/tasks?limit=&offset=&status=` | 任务列表 |
| GET | `/admin/tasks/{id}` | 任务详情 |
| POST | `/admin/tasks/{id}/cancel` | 取消 |
| GET | `/admin/connections` | 活跃会话 |
| POST | `/admin/connections/{id}/close` | 断开会话 |

## 被控端（edge）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/edge/devices?sort=&limit=` | 设备列表（只有 `device_code`） |
| POST | `/admin/edge/devices/{id}/reset` | 作废身份 |
| POST | `/admin/edge/devices/{id}/restore` | 恢复 |
| POST | `/admin/edge/devices/purge` | 批量清理，先 `{"dry_run":true}` |

## 知识库

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/kb/draft` | 草稿（含 `revision`） |
| PUT | `/admin/kb/draft/files/{path}` | 写文件，body 必须带 `expected_revision` |
| DELETE | `/admin/kb/draft/files/{path}` | 删文件，同样带 `expected_revision` |
| POST | `/admin/kb/releases` | 发布（版本号由 center 分配） |
| GET | `/admin/kb/releases/{version}` | 版本详情 |
| GET | `/admin/kb/releases/{version}/diff` | 版本差异 |
| GET | `/admin/kb/documents/{path}` | 读已发布文档 |
| GET | `/admin/kb/search?q=` | center 侧检索 |
| GET | `/admin/kb/submissions?status=` | 提交列表 |
| POST | `/admin/kb/submissions/{id}/review` | 审核 |
| POST | `/admin/kb/submissions/{id}/apply-to-draft` | 应用到草稿 |
| GET/POST | `/admin/kb/nodes` | 节点列表 / 新建（返回一次性 `client_token`） |
| DELETE | `/admin/kb/nodes/{node_id}` | 停用节点并撤销令牌 |

## 审计

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/audit?limit=&offset=&action=` | 审计日志（不可删） |

## 错误形状

```json
{"error": {"code": "E_...", "message": "...", "retryable": false, "source": "center", "hint": "..."}}
```
