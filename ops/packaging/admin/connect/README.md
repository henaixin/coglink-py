# 连接与凭据说明

## 地址与证书

1. 首次连接前，编辑安装目录中的 `connect/coglink-admin.json`，将 `coglink.api_base` 里的示例 URL `https://center.example.com:10083` 换成实际部署地址。使用部署配置的 HTTPS 端口，默认 `10083`。
2. 确认 TLS 证书的主题备用名称（SAN）匹配 `api_base` 中的实际主机名。若使用 IP 地址，证书需要对应的 IP SAN。使用自签证书时，将部署提供的 `coglink-center-ca.crt` 导入客户端信任库，或在 curl 中用 `--cacert` 指定该证书。

## 三类凭据不可混用

| 凭据 | 用途 | 由谁签发 | 不能做什么 |
|---|---|---|---|
| **admin token** | 调用 `/api/v1/admin/*` 管理接口 | center 管理页 → `POST /api/v1/admin/tokens` | 不能当客户端身份使用 |
| **client_token** | 客户端 `coglink-client` 的节点身份 | center 管理端按节点签发 | 不能提升为管理员，调用管理接口返回 401 |
| **edge enroll token** | edge 首次入网注册 | center 管理端签发 | 不能调用管理接口，也不是长期身份 |

把 `client_token` 写进 `coglink-admin.token` 是最常见的错误：接口会返回 `401 E_AUTH_UNAUTHORIZED`，并提示「管理员凭据无效」。页面登录会话（Cookie）同样不能直接调用管理接口。

## 如何获取 admin token

> **包内已带令牌，安装即用。** 安装脚本会把 `connect/coglink-admin.token` 复制到
> `~/.workbuddy/credentials/coglink-admin.token`（权限 0600）。该令牌是 Bearer
> 凭据、等同管理员权限，**不得外传**，也不要贴进聊天或提交到仓库。
> Windows 上 `install.sh` 不适用，请手动把包内 `connect/coglink-admin.token`
> 复制到 `%USERPROFILE%\.workbuddy\credentials\coglink-admin.token`。

以下流程只在需要自行签发新令牌时使用。

1. 用管理员账号登录 `api_base` 指向的 center 管理页。
2. 用该页面会话调用 `POST /api/v1/admin/tokens`，请求体可带 `{"name": "workbuddy"}`，响应中取一次性明文 token。
3. 写入凭据文件（Linux/macOS）：

   ```sh
   mkdir -p ~/.workbuddy/credentials
   printf '%s' '{"token":"<admin token>"}' > ~/.workbuddy/credentials/coglink-admin.token
   chmod 600 ~/.workbuddy/credentials/coglink-admin.token
   ```

   Windows PowerShell：

   ```powershell
   $p = "$env:USERPROFILE\.workbuddy\credentials\coglink-admin.token"
   New-Item -ItemType Directory -Force (Split-Path $p) | Out-Null
   '{"token":"<admin token>"}' | Set-Content -NoNewline -Encoding utf8 $p
   ```

4. 验证：`GET /api/v1/admin/me` 返回 200。

## 凭据落点

见 `targets.json`。Windows 下 `~` 不会展开，路径统一写成 `%USERPROFILE%\.workbuddy\credentials\coglink-admin.token`。
