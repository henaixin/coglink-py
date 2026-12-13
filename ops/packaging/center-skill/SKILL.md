---
name: coglink-center-admin
description: 通过 CogLink center 的 /api/v1/admin 接口做中心端管理：审核知识库提交、维护草稿、发布版本、建节点发 client_token、查看设备与任务、看审计。只走 HTTP，不含 MCP 工具。
---

# CogLink 中心端管理

center 的管理面就是一组 HTTP 接口：`https://center.example.com:10083/api/v1/admin/*`。
本 Skill 给你**可执行的助手脚本**，你不需要自己拼 cookie 和 CSRF。

## 一、先确认能连上

先把命令里的示例 URL 换成实际 center 的 HTTPS 地址，保留部署使用的端口（默认 `10083`）。探活和登录请在同一个 shell 中执行。

```bash
export COGLINK_CENTER="https://center.example.com:10083"
bash scripts/admin.sh ping
```

`status:200` 表示接口已响应。首次探活未登录时，`status:401` 也表示已连到接口，可以继续登录。连接失败时先检查地址和网络。

## 二、登录（一次，会自动保存会话）

```bash
export COGLINK_ADMIN_USER="admin"
export COGLINK_ADMIN_PASSWORD="<密码>"
bash scripts/admin.sh login
```

会话保存在 `~/.coglink-admin/session`（0600），后续调用自动带上 cookie 与 CSRF。
**不要把密码写进任何文件或提交记录。**

## 三、常用操作

| 想做什么 | 命令 |
|---|---|
| 看概览 | `bash scripts/admin.sh overview` |
| 看草稿状态 | `bash scripts/admin.sh GET /api/v1/admin/kb/draft` |
| 草稿里加/改文件 | `bash scripts/admin.sh put-draft "docs/a.md" ./a.md` |
| 发布新版本 | `bash scripts/admin.sh publish "本次说明"` |
| 列出提交 | `bash scripts/admin.sh GET /api/v1/admin/kb/submissions?status=pending` |
| 审核提交 | `bash scripts/admin.sh POST /api/v1/admin/kb/submissions/<id>/review '{"decision":"approve","comment":"ok"}'` |
| 建知识库节点（拿 client_token） | `bash scripts/admin.sh create-node "office-pc"` |
| 列节点 | `bash scripts/admin.sh GET /api/v1/admin/kb/nodes` |
| 列被控端 | `bash scripts/admin.sh GET /api/v1/admin/edge/devices` |
| 列任务 | `bash scripts/admin.sh GET /api/v1/admin/tasks?limit=20` |
| 取消任务 | `bash scripts/admin.sh POST /api/v1/admin/tasks/<task_id>/cancel '{}'` |
| 看审计 | `bash scripts/admin.sh GET /api/v1/admin/audit?limit=50` |

任何接口都能用裸调用：`bash scripts/admin.sh GET <path>` / `bash scripts/admin.sh POST <path> '<json>'`。

## 四、必须遵守的约束

1. **写草稿必须带 `expected_revision`**：先 `GET /kb/draft` 拿当前值，写完响应里会有新的 revision。
   `put-draft` 已自动处理；手工调接口时不要漏。
2. **版本号由 center 分配**，不要自选 `V1.1` 之类。
3. **已发布版本不能改**，要改就改草稿再发新版。
4. **看不到 `device_secret`**：所有接口只返回 `device_code`，这是设计如此，不要试图绕过。
5. **不能代替 edge 执行命令**：执行类操作属于控制端 `ljb_*`（MCP），不在本 Skill 范围。
6. **删除类操作先 dry-run**：`purge` 一定带 `dry_run: true` 先看影响面。

## 五、批量导入知识库

目录导入不要用页面点，用仓库里的 `tools/import_kb.py`（只调本 Skill 同一套接口）：

```bash
python3 tools/import_kb.py --base "$COGLINK_CENTER" \
  --user admin --password "$COGLINK_ADMIN_PASSWORD" \
  --src /data/VaultRelay/Corerain-Work
```

它按路径覆盖、结尾自动发布，幂等，可重复跑。

## 六、出错怎么读

所有错误都是同一个形状：

```json
{"error": {"code": "E_...", "message": "...", "retryable": false, "source": "center", "hint": "..."}}
```

- `E_AUTH_UNAUTHORIZED`：会话过期 → 重新 `login`
- `E_KB_REVISION_CONFLICT`：草稿被人改过 → 重新 `GET /kb/draft` 再写
- `E_INVALID_PARAMS`：看 `details.field` 是哪个字段
- `retryable: true` 才重试，其余直接报给用户

接口全表见 `reference/api.md`。
