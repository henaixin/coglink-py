# CogLink Admin API 速查

基址与版本来自外置 `admin.yaml`：

- `center.api_base`：含 scheme、主机与端口；
- `center.api_version`：当前为 `v1`。

下表路径省略 `/api/<api_version>` 前缀；认证头为
`Authorization: Bearer <credentials.admin_token>`。提供 `center.ca_pem` 时使用该 CA，省略时使用系统默认信任库，TLS 始终验证主机名。

## 身份与令牌

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/me` | 当前身份 |
| GET/POST | `/admin/tokens` | 列/建管理员令牌 |
| DELETE | `/admin/tokens/{token_id}` | 撤销令牌 |

`POST /admin/tokens` 的 body：`{"name":"agent","role":"admin","ttl_days":90}`。
`role` 取 `viewer|operator|admin`，**默认 `viewer`；写操作必须显式给 `admin`**。
`ttl_days` 缺省取 `security.admin_token_ttl_days`（默认 90 天）。到期后统一返回
`401 E_AUTH_UNAUTHORIZED`；在到期前检查列表里的 `expires_at`，并重新导出/分发
`admin.yaml`。创建响应的明文 `token` 只出现一次。

## 概览 / 任务 / 连接

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/overview` | 任务、设备、连接、配额汇总 |
| GET | `/admin/tasks?limit=&cursor=&status=` | 任务列表 |
| GET | `/admin/tasks/{id}` | 任务详情 |
| POST | `/admin/tasks/{id}/cancel` | 取消 |
| GET | `/admin/connections` | 活跃会话 |
| POST | `/admin/connections/{id}/close` | 断开会话 |

任务分页是 keyset：把上一页响应的 `next_cursor` 原样放进 `cursor`；`next_cursor`
为空即结束。没有 `offset` 参数。

## 被控端（edge）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/devices?sort=&limit=` | 设备列表（只有 `device_code`） |
| POST | `/admin/edge/devices/{id}/reset` | 作废身份，body `{"reason":"..."}` |
| POST | `/admin/edge/devices/{id}/restore` | 恢复 |
| POST | `/admin/edge/devices/purge` | 批量清理，body 见下表 |

清理最小 body：

```json
{"older_than_days":90,"reason":"clear stale devices","dry_run":true}
```

`older_than_days` 必须 ≥1；`reason` 必填；`dry_run` 缺省 `true`。可选
`state`（默认 `["active"]`）与 `cursor`。先预演，确认影响面后再用相同的
`older_than_days`/`reason` 把 `dry_run` 改为 `false`。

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

### 知识库写接口 body

| 方法 | 路径 | body |
|---|---|---|
| PUT | `/admin/kb/draft/files/{path}` | `content` 或 `content_base64` 二选一；`expected_revision` 必填（≥1） |
| DELETE | `/admin/kb/draft/files/{path}` | `expected_revision` 必填（≥1）；可放 JSON body 或 query |
| POST | `/admin/kb/submissions/{id}/review` | `{"status":"accepted","stage":true}` 可同时加入待发布；`comment` 可选且 ≤2000 字符 |

草稿写文件最小示例：

```json
{"content":"# hello\n","expected_revision":3}
```

审核最小示例：

```json
{"status":"accepted","comment":"内容已核对"}
```

## 客户端

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/clients` | 列表：在线/离线、最近连接、客户端版本、知识库已应用/最新版本、同步状态 |
| POST | `/admin/clients` | 签发一次性激活码：`{"name":"张三-笔记本","ttl_hours":24}` |
| GET | `/admin/clients/{node_id}` | 详情 + 最近同步事件 |
| PUT | `/admin/clients/{node_id}` | `{"name":"..."}` 或 `{"enabled":false}`；至少一个 |
| DELETE | `/admin/clients/{node_id}` | 删除身份并断开在线 WS；提交/审计历史保留 |

激活码明文只在 `POST` 响应出现一次；客户端兑换后才得到 `node_id` + `client_token`。

## 登记令牌

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/edge/enroll-tokens` | 列出批次（元数据与用量） |
| POST | `/admin/edge/enroll-tokens` | 签发一批，明文只返回一次 |
| DELETE | `/admin/edge/enroll-tokens/{enroll_id}` | 吊销整批 |

签发 body：`{"batch":"prod","max_uses":100,"expires_days":365}`。
`batch` 必填；`max_uses` 取 1~1000000，缺省 1000；`expires_days` 取 1~3650，
缺省 365；`expires_days` 与 `expires_at`（RFC 3339）二选一。响应里的明文
`token` 只出现一次，之后只能看到 `used_count` 等元数据。

## 审计

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/audit?limit=&cursor=&action=` | 审计日志（不可删） |

审计分页与任务相同：把响应里的 `next_cursor` 作为下一页的 `cursor`，为空即结束；
不支持 `offset`。

## 错误形状

```json
{"error": {"code": "E_...", "message": "...", "retryable": false, "source": "center", "hint": "..."}}
```
