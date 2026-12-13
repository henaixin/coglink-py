# 连接与凭据说明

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

1. 用管理员账号登录 `https://center.example.com:10083` 管理页。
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

## 地址与证书

- `api_base`：`https://center.example.com:10083`，端口就是 **10083**，不是 443。
- 该入口使用自签证书（SAN 含 `center.example.com`）。curl 需 `-k` 或用包内 `coglink-center-ca.crt`；严格校验证书的客户端需先导入该 CA。

## 凭据落点

见 `targets.json`。Windows 下 `~` 不会展开，路径统一写成 `%USERPROFILE%\.workbuddy\credentials\coglink-admin.token`。
