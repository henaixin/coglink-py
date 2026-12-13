# 安装说明（coglink-admin 1.3.2）

`install.sh` 是 POSIX 脚本；Windows 请在 Git Bash / WSL 下运行，或直接把 `skills/coglink-admin/` 拷到 `%USERPROFILE%\.workbuddy\skills\coglink-admin\`。

```sh
./install.sh --check
./install.sh                    # root → /opt/coglink-admin，普通用户 → ~/.local/share/coglink/admin
./install.sh --verify
```

装完后：

- Skill：`<prefix>/skills/coglink-admin/SKILL.md`
- 连接配置：首次连接前将 `<prefix>/connect/coglink-admin.json` 中的 `coglink.api_base` 改为实际 center 的 HTTPS 地址，详见 `connect/README.md`。
- 凭据说明：`<prefix>/connect/README.md`（admin token 的签发与落盘）
- 接口快照：`<prefix>/openapi/coglink-admin.openapi.json`（1.3.2）

管理操作只走 HTTP；不需要 MCP，也不会写任何用户级客户端配置。

## Windows 凭据路径

Windows 不展开 `~`，凭据文件写到：

```text
%USERPROFILE%\.workbuddy\credentials\coglink-admin.token
```

内容为 `{"token":"<admin token>"}`，并限制为当前用户可读。获取方式见 `connect/README.md`。

## 网络

出网放行 **tcp/10083**（center 实际监听端口），不是 443。TLS 为自签证书，严格校验的客户端需导入 `coglink-center-ca.crt`。
