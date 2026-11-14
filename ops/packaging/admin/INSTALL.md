# 安装说明

```sh
./install.sh --check
./install.sh                    # root → /opt/coglink-admin，普通用户 → ~/.local/share/coglink/admin
./install.sh --verify
```

装完后：

- Skill：`<prefix>/skills/coglink-admin/SKILL.md`
- 连接配置：`<prefix>/connect/coglink-admin.json`（把 `api_base` 改成实际 center 地址）
- 接口快照：`<prefix>/openapi/coglink-admin.openapi.json`

管理操作只走 HTTP；不需要 MCP，也不会写任何用户级客户端配置。
