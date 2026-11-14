# R4 · Agent 调用示例（Bearer 全闭环）

本文只使用 `Authorization: Bearer <admin token>`，不依赖浏览器 cookie，也不需要 CSRF 头。
命令可以照着敲：把两个变量改成自己的地址与令牌即可。

```bash
export CENTER="https://coglink.example.com"
export TOKEN="$(cat /path/to/admin-token.txt)"   # 管理员在 token 管理里签发，只显示一次
```

> 令牌权限：`viewer` 只读；`operator` 可审核、可把已接受提交纳入草稿；
> 发布版本需要 `admin`。服务端逐条判定，下面用 admin token 走完整链路。

---

## 0. 先看机器可读契约

`/openapi.json` 由服务真实路由生成（OpenAPI 3.1），不是手写文件。任何字段不确定时先查它：

```bash
curl -fsS "$CENTER/openapi.json" | jq '.openapi, (.paths | keys)'
curl -fsS "$CENTER/openapi.json" | jq '.paths["/api/v1/admin/kb/releases"]'
```

所有响应都是统一错误对象，失败时优先读 `error.code` 与 `error.request_id`：

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$CENTER/api/v1/admin/kb/draft"
```

---

## 1. 查询：版本、提交、节点

```bash
# 版本历史
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/releases" | jq

# 待审核提交（默认 status=pending）
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/submissions?status=pending" | jq

# 单个提交的完整内容与 diff
SUBMISSION_ID="$(curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/submissions?status=pending" | jq -r '.submissions[0].submission_id')"
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/submissions/$SUBMISSION_ID" | jq

# 节点分发状态
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/nodes" | jq
```

---

## 2. 审核：接受一条提交

```bash
curl -fsS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"status":"accepted","comment":"板卡说明补齐，接受"}' \
  "$CENTER/api/v1/admin/kb/submissions/$SUBMISSION_ID/review" | jq
```

拒绝时把 `accepted` 改成 `rejected`，`comment` 写清原因。重复审核返回 `E_KB_SUBMISSION_REVIEWED`。

---

## 3. 草稿：读取基线、修改文件、再读一次

```bash
# 草稿元数据（revision 是后续写操作的乐观锁）
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/draft" | jq

REVISION="$(curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/draft" | jq -r '.revision')"

# 读取草稿中的文件
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/draft/files/docs/base.md" | jq

# 写入/新增文件；内容为原文，expected_revision 不符会返回冲突
curl -fsS -X PUT \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg c '# 板卡说明\n\n更新于 R4。\n' --argjson r "$REVISION" \
        '{content:$c, expected_revision:$r}')" \
  "$CENTER/api/v1/admin/kb/draft/files/docs/base.md" | jq
```

把已接受的提交并入草稿（可选；基线冲突会返回 `E_KB_BASE_CONFLICT`）：

```bash
curl -fsS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}' \
  "$CENTER/api/v1/admin/kb/submissions/$SUBMISSION_ID/apply-to-draft" | jq
```

---

## 4. 发布：写操作带幂等键

```bash
curl -fsS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: release-$(date +%Y%m%d-%H%M%S)" \
  -d '{"summary":"纳入已接受提交"}' \
  "$CENTER/api/v1/admin/kb/releases" | jq
```

成功返回 `201` 和新版本号（例如 `V1.1`）。同一次请求重试时沿用同一个
`Idempotency-Key`，不会重复发布；换新键才会产生新版本。

---

## 5. 验证发布结果

```bash
# 发布详情
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "$CENTER/api/v1/admin/kb/releases/V1.1" | jq

# 控制端实际拉到的版本（用 client_token，不是 admin token）
curl -fsS -H "Authorization: Bearer $CLIENT_TOKEN" \
  "$CENTER/api/v1/kb/releases/current" | jq
```

---

## 排障要点

| 现象 | 先看什么 |
|---|---|
| 401 | Bearer 是否过期/撤销；`error.request_id` 与服务日志能否对上 |
| 403 | 当前 token 角色是否够用（viewer < operator < admin） |
| 409/`E_KB_BASE_CONFLICT` | 草稿 `revision` 是否已变化；重新读草稿再提交 |
| 发布重复 | 是否复用了 `Idempotency-Key`；同一个键返回首次结果 |
| 任何 5xx | 带 `error.request_id` 查 center 日志，页面与 API 共用同一个 ID |
