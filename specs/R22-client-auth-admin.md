# R22 · 客户端鉴权收口 + 客户端管理 + 待发布发布流

> 触发：42.4.50.11（ARM64 / 1.4.1）现场反馈
> 1. Agent 安装成功后，`sync_status`/知识库 HTTP 一直连不上（401），但 WS 能注册；
> 2. 管理页只能看“分发状态”，看不到 client 用户，也不能增删改查/启停；
> 3. 审核通过后只能通过 Agent 调 apply-to-draft，管理页缺少“审核 → 待发布 → 手动统一发布”。

## 一、根因（问题 1）

`src/coglink/center/knowledge/auth.py` 的 `ClientTokenAuthenticator.authenticate()` 在
**没有 `node_id`** 时只取 `ORDER BY entity_id LIMIT 1` 的一个启用 client 校验 token。

现场 42.4.50.11 有 7 个 client。新登记终端（`01M8VM892X77RY72C275D5MDNG`）的 WS
`register` 带 `entity_id`，所以能显示注册成功；但 `/api/v1/kb/releases/current`、
`/manifest`、`/bundle`、`GET /submissions` 这些“无路径 node_id”的端点不带 node_id，
服务端只拿字典序第一个 client 的哈希校验，必然 401。结果：

- WS 在线；
- `sync_status` 在 `GET current` 就失败；
- `kb_node_applied` 永远不出现该节点，管理页“分发状态”也看不到版本。

这与“client 用激活码拿到 token + node_id 后，后续所有请求只带这两个”目标冲突。

## 二、鉴权口径（问题 1 修复 + 需求）

### 2.1 client

- 激活码（`client_enroll-*`）只兑换一次，返回 **`node_id` + `client_token`**。
- 后续所有访问只使用这两个值：
  - WS：`register(role=client, entity_id=node_id, secret=client_token)`；
  - HTTP：`Authorization: Bearer <client_token>` + `X-CogLink-Node-Id: <node_id>`。
- 服务端规则：
  1. 有 `X-CogLink-Node-Id`：按 `(role='client', entity_id=node_id)` 取一行，校验 token；
  2. 无 `X-CogLink-Node-Id`：保留旧兼容路径——只按字典序取第一个启用 client 校验；
     这个路径本来也只能让一个客户端通过，新客户端必须带头。失败请求仍最多一次
     argon2（A3）。
  3. 路径/请求体里的 `node_id` 与头不一致 → 401，禁止拿 A 的 token 操作 B。
- 客户端 `SyncTools` 在 `_request()` 与 bundle 下载流里统一加该头。

### 2.2 edge（确认答复，不改协议）

- 激活/内置登记令牌（`edge_enroll-*`）兑换返回 **`device_id` + `device_secret` + `device_code`**。
- 后续 WS 注册使用 `entity_id=device_id` + `secret=device_secret`。
- **`device_id` 不是凭据**：只有 `device_id` 无法访问；必须同时持有 `device_secret`。
  `device_code` 只是给人看的设备码，不能用于认证。
- 结论：edge 与 client 一样，激活码换到“ID + 长期 secret”，后续用这两个值；
  不允许“知道 device_id 就能访问”。

## 三、客户端管理（问题 2）

新增管理 API（前缀 `/api/v1/admin/clients`，全部走 AdminGate + 审计）：

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| GET | `/api/v1/admin/clients` | viewer/operator/admin | 列表：连接状态 + 知识库分发状态合并 |
| GET | `/api/v1/admin/clients/{node_id}` | 同上 | 详情 + 最近同步事件 |
| POST | `/api/v1/admin/clients` | admin | 签发一次性激活码（`name`、`ttl_hours` 1..168），明文只返回一次 |
| PUT | `/api/v1/admin/clients/{node_id}` | admin | 改名 / 启用 / 停用（`name`、`enabled` 至少一个） |
| DELETE | `/api/v1/admin/clients/{node_id}` | admin | 删除 client 身份与 kb_node（保留提交/审计历史），并断开在线 WS |

列表字段（合并 `forward.principal` + `knowledge.kb_node` + `kb_node_applied` + 连接表）：

```json
{
  "node_id": "...",
  "name": "张三-笔记本",
  "enabled": true,
  "principal_enabled": true,
  "node_enabled": true,
  "online": false,
  "client_version": "1.4.1",
  "last_seen_at": "2026-12-02T15:07:57.750Z",
  "created_at": "...",
  "applied_version": "V1.1",
  "latest_version": "V1.1",
  "update_available": false,
  "last_status": "ok",
  "last_check_at": "...",
  "last_sync_at": "...",
  "last_error_code": null
}
```

页面 `/admin/clients` 取代导航里的“分发状态”，一页同时显示：

- 在线/离线、最近连接、客户端版本；
- 当前知识库版本 / 中心最新版本 / 是否可更新 / 最近同步结果；
- 改名、启用、停用、删除、查看详情；
- 新建客户端 → 显示一次性激活码。

`/admin/kb/nodes` 旧页面保留（兼容旧书签），但导航改为“客户端”。

## 四、审核 → 待发布 → 手动发布（问题 3）

### 4.1 数据

迁移 `migrations/center_knowledge/0002_submission_staging.sql`：

```sql
ALTER TABLE kb_submission ADD COLUMN staged_at TEXT;
ALTER TABLE kb_submission ADD COLUMN staged_revision INTEGER;
ALTER TABLE kb_submission ADD COLUMN published_version TEXT;
```

- `staged_at` 非空 = 已进入当前草稿（待发布）；
- `staged_revision` = 加入时的草稿 revision；
- `published_version` 非空 = 该提交已随某个版本发布。

### 4.2 流程

1. 审核通过（`accepted`）时可选择 `stage=true`：同一请求内把该提交的文件变化应用进草稿，
   并写 `staged_at/staged_revision`；管理页默认勾选“接受并加入待发布”。
2. 可连续审核多个提交；每个都进入同一份草稿（待发布）。
3. 管理页“待发布”页显示草稿文件、revision、base_version，以及已纳入的提交；
   只有 admin 能看到并点击“发布”按钮。
4. 发布事务在创建新版本的同时，把 `staged_revision <= 当前 revision` 的已暂存提交
   标记 `published_version=新版本`；发布失败整体回滚。
5. 不接受“审核通过即自动发布”；发布必须由人手动点击。

### 4.3 页面

- 提交列表：状态筛选 + 复选框 + “批量接受并加入待发布”；
- 提交详情：“接受并加入待发布”“仅接受”“拒绝”；
- 草稿页标题改为“待发布”，列出已纳入的提交与发布按钮；
- 已发布提交显示 `published_version`，不可再次加入。

## 五、验收

1. 多 client 下，新 client 带 `X-CogLink-Node-Id` 能通过 current/manifest/bundle/submissions；
   不带头的旧 client 仅在一个启用 client 时可用；错误 token 仍然 401。
2. 失败 Bearer 默认路径最多 1 次 argon2；`compat_client_scan=true` 的过渡窗口
   最多 64 次（逐 client），且验证放到线程池，不阻塞 asyncio 事件循环。
3. 管理页创建 client → 得到激活码 → 兑换 → 列表出现“在线/离线 + 知识库版本”；
   改名、停用、启用、删除均生效并留审计；停用后 WS 断开、KB 401。
4. 审核两个提交 → 都显示“待发布” → 一次发布生成一个新版本 → 两个提交都带
   `published_version`；不点发布不会产生新版本。
5. `ruff check .`、`mypy src`、定向 `pytest` 全绿。

## 六、边界

- 不新增 MCP 工具、不改 46 个错误码、不新增 WS 消息。
- 新增的是管理 HTTP 路由与页面，属于既有 Admin API 扩展。
- 不把 `client_token` / `device_secret` / 激活码明文写入日志、审计、页面列表。
- 删除 client 保留 `kb_submission` 与 `kb_sync_event` 历史；只删身份与节点行。
