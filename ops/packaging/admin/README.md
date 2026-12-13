# CogLink 中心端管理包 1.3.2

把整个目录交给中心端 Agent，说：安装 CogLink 管理 Skill。

- center：`https://center.example.com:10083`（自签证书，端口 **10083**）
- 安装后先读 `skills/coglink-admin/SKILL.md`，连接配置见 `connect/coglink-admin.json`，凭据说明见 `connect/README.md`
- 接口快照：`openapi/coglink-admin.openapi.json`（1.3.2，2026-11-22 对真实 center 逐路径探测生成）

本包只有 Skill、HTTP 连接配置和接口快照：没有可执行代码，没有 `bin/`，也不注册 MCP server。
`manifest.build` 中的 PyInstaller/Python 字段为打包模板遗留，不代表本包含二进制产物。

## 路由要点

- 设备列表：`GET /api/v1/admin/devices`（`/admin/edge/devices` 实测 404）
- 草稿：`/admin/kb/draft`（单数）
- 审计：`/admin/audit`（`/admin/audit/logs` 404）
- 清理设备：`POST /admin/edge/devices/purge`（仅 POST）
- 当前 center 上 `/admin/edge/enroll-tokens`、`/admin/edge/enroll-events` 均返回 404；不存在独立的分发查询接口，禁止自行拼接。

管理令牌与客户端 `client_token` 是两条独立签发链路，不可混用。签发与落盘步骤见 `connect/README.md`。
