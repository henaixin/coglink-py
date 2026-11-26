# R21 · 控制端一次性登记（center）

> 目标：一个 center 服务多个控制端。管理员签发短期一次性登记码，控制端兑换后得到
> 独立 `node_id` + `client_token`，复用既有 `principal(role='client')` / `kb_node` 模型。
> 本轮不升版本、不新增 MCP 工具、不新增 WS 消息、不新增错误码。

## 1. 数据

迁移：`migrations/center_forward/0004_client_enroll.sql`

```sql
client_enroll_token(
  enroll_id    TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  token_hash   TEXT NOT NULL,       -- argon2id，仅存哈希
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  used_at      TEXT NULL,
  used_node_id TEXT NULL
)
```

索引：`token_hash`、`expires_at`。登记码格式固定为
`client_enroll-<32 lowercase hex>`，由 `secrets.token_hex(16)` 生成。

## 2. CLI

```text
coglink-center create-client-enrollment \
  --config <center.yaml> \
  --name <display-name> \
  [--ttl-hours <1..168>] \
  [--json]
```

- `--name` 必填且不能为空白。
- `--ttl-hours` 默认 `24`，范围 `1..168`（7 天）。
- `--json` 输出且仅输出：`{"code","name","expires_at"}`。
- 人类可读输出只显示一次 code；数据库只存 `hash_secret(code)`（argon2id）。
- code 不写日志、不写入错误信息。

## 3. 公开兑换 API

```http
POST /api/v1/client/enroll
Content-Type: application/json

{"code":"client_enroll-...","client_version":"1.4.1"}
```

`client_version` 可选；`code` 是 bearer secret，不经过 `Authorization`。

成功：`201`

```json
{"node_id":"<ULID>","client_token":"<plaintext-once>","name":"<display-name>"}
```

- 新建 `principal(role='client')`：`principal_id` 为新 ULID，`entity_id=node_id`，
  `name` 取登记码行，`secret_hash=hash_secret(client_token)`。
- 新建 `knowledge.kb_node`：`node_id` 与 principal 的 `entity_id` 完全一致。
- `client_token` 明文只在 201 响应中出现一次，不落库、不写日志。

错误码仅复用既有 46 个码：

| 情况 | HTTP | code |
|---|---:|---|
| code 格式不合法、请求字段非法 | 400 | `E_INVALID_PARAMS` |
| code 未命中、已使用、已过期 | 401 | `E_AUTH_UNAUTHORIZED` |
| forward/knowledge 落库或补偿异常 | 500 | `E_INTERNAL` |

错误 message/hint 不回显 code 或 token。

## 4. 一次性与跨库补偿

1. 先按登记码逐行 `verify_secret`（argon2id 带盐，不能按哈希检索）。
2. forward 单事务内执行条件 UPDATE：
   `SET used_at=?, used_node_id=? WHERE enroll_id=? AND used_at IS NULL AND expires_at > ?`。
   `rowcount != 1` 即视为已兑换；并发请求只有一个能命中。
3. 同一 forward 事务插入 principal。
4. 提交后写 knowledge.kb_node。
5. knowledge 失败：forward 事务删除本请求刚建的 principal，并仅当
   `used_node_id` 与本次 node_id 一致时清空 `used_at/used_node_id`；最终返回 `E_INTERNAL`。

## 5. 验收

- `tests/unit/test_client_enrollment.py`
  - CLI 格式、JSON 契约、TTL 边界、只存 argon2id 哈希；
  - 两个并发兑换恰好一个成功、一个 `E_AUTH_UNAUTHORIZED`。
- `tests/contract/test_client_enrollment_api.py`
  - 成功兑换、重复拒绝、过期拒绝、非法格式拒绝；
  - principal 与 kb_node 的 `node_id` 一致，且新 `client_token` 可认证；
  - knowledge 写入失败时 principal 与 used 标记均补偿回滚。
- 冻结检查：17 个 MCP 工具不变；46 个错误码不变；无新 WS 消息。
