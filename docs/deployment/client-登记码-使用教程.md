# CogLink Client 一次性登记码：签发与使用

适用版本：**1.4.2 起**。读者：center 管理员、终端用户、安装 Agent。

## 0. 先分清三个东西

| 名称 | 是什么 | 谁生成 | 用途 |
|---|---|---|---|
| `client_enroll-...` code | 一次性登记码，有有效期 | center 管理员 | 让一台终端领取自己的身份 |
| `node_id` / `client.id` | 这台终端的长期节点 ID | center 兑换时生成 | center 用它区分不同 client |
| `client_token` | 这台终端的长期凭据 | center 兑换时生成 | 后续 WS / 知识库鉴权 |

流程：

```text
管理员签发 code
  -> 用户/Agent 拿到 code
  -> coglink-client init --enrollment-code-file code.txt
  -> center 校验：未使用、未过期
  -> center 创建独立 node_id + client_token
  -> code 立即作废
  -> 后续 center 用 node_id 区分终端，用 client_token 鉴权
```

关键点：

- **code 不是 client_token**，兑换一次后失效。
- **center 不用 code 长期区分节点**；兑换后看 `node_id`。
- **一个终端一个 code**；同一个 code 不能给两台终端。
- `client_enroll-...` 是 client 的；`edge_enroll-...` 是 edge 的，不要混用。
- 兑换后的所有 HTTP 请求都带 **`Authorization: Bearer <client_token>` +
  `X-CogLink-Node-Id: <node_id>`**；1.4.2+ 的 client 已自动带，不需要手工加。

> **多 client 现场（R22）**：旧 client（1.3.x/1.4.0/1.4.1，**历史版本**）不带
> `X-CogLink-Node-Id`，center 只能按旧逻辑认出字典序第一个启用 client，其余终端 KB HTTP 401
> （WS 仍能注册成功）。升级客户端之前，可在 center.yaml 的 `knowledge:` 段临时加
> `compat_client_scan: true` 并重启（逐个比对最多 64 个启用 client，失败请求最多 64 次
> argon2，并发上限 2），升级完必须改回 `false`（默认值）并重启。1.4.2+ client 不依赖该开关。

## 1. 管理员签发 code

有两种方式，效果相同（都生成一次性 `client_enroll-*` code，明文只显示一次）。

### 方式 A：管理页 / API（1.4.2+）

管理页 `/admin/clients` →“新建客户端”，填名称与有效期（`ttl_hours` 1–168），页面只在
创建当时显示一次激活码，关闭后无法找回。API 等价：

```bash
# ADMIN_TOKEN 取自目标机 data/center-info.yaml 的 tokens.admin_token（带双引号的 YAML 字符串，
# 提取后要去掉引号）；不要把它打印到终端或写进工单
BASE=http://127.0.0.1:<宿主机端口>      # 以目标机 compose.yaml 的 ports 为准
curl -fsS -X POST "$BASE/api/v1/admin/clients" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"张三-笔记本","ttl_hours":24}'
```

响应里的 `code` 就是激活码（响应带 `Cache-Control: no-store`）。该终端兑换后，
同一页面会出现该 client 的在线状态与知识库版本；可改名、停用/启用、删除（见
[交付与部署手册](交付与部署手册.md) 的“客户端管理”一节）。`config-client`
（来自 `center.yaml` 的 `tokens.client`）不能在页面/API 删除，会返回 `E_CONFLICT`。

### 方式 B：命令行（在 center 部署目录执行）

下面的目录是**目标机实际部署目录**（含 `compose.yaml` 与 `center.yaml` 的那一层），
版本号与路径以你机器为准；v2 包解压后是 `.../CogLink-Center-<版本>-linux-<arch>/`。

#### site-a

```bash
cd <site-a 目标机实际部署目录>     # 例：/home/corerain/software/coglink-py-server/<版本>

docker compose exec -T center \
  coglink-center create-client-enrollment \
  --config /etc/coglink/center.yaml \
  --name "张三-笔记本" \
  --ttl-hours 24 \
  --json
```

#### site-b

site-b 的 Docker 是 23，使用 `docker-compose`（独立 v2 二进制，没有 `docker compose` 插件；
42.4.50.11 现场为 `/usr/local/bin/docker-compose` v2.17.3）：

```bash
cd <site-b 目标机实际部署目录>
# 42.4.50.11 当前为：/home/corerain/naixin/coglink-py-server-1.4.2/CogLink-Center-1.4.2-linux-arm64

docker-compose exec -T center \
  coglink-center create-client-enrollment \
  --config /etc/coglink/center.yaml \
  --name "李四-办公机" \
  --ttl-hours 24 \
  --json
```

输出示例：

```json
{
  "code": "client_enroll-0123456789abcdef0123456789abcdef",
  "name": "张三-笔记本",
  "expires_at": "2026-11-28T10:00:00Z"
}
```

参数：

- `--name`：给这台终端一个可读名字，写进 `node_id` 对应的 `kb_node`。
- `--ttl-hours`：1–168 小时，默认 24。
- `--json`：只输出 JSON，便于脚本或安全工具接收。

只把 `code` 给对方，不要附带 `client_token`（此时还没有）。

## 2. 安全传给终端

**不要**：

- 放进 MCP/Skill zip 或 kit
- 发群聊、工单、普通邮件
- 写进仓库、脚本或命令行历史
- 同一个 code 给两台终端

推荐：

- 1Password / Bitwarden Send 等一次性密码工具
- 加密消息
- 管理员当面输入
- 受控审批单的敏感字段

code 默认 24 小时过期；过期后重新签发即可。

## 3. 终端兑换 code

### Linux / macOS

```bash
cd <MCP 安装目录>

umask 077
printf '%s\n' 'client_enroll-...' > code.txt
chmod 600 code.txt

./bin/coglink-client init \
  --config config/client.yaml \
  --enrollment-code-file code.txt
```

### Windows PowerShell

```powershell
Set-Location <MCP 安装目录>

Set-Content -Encoding ascii -Path code.txt -Value 'client_enroll-...'
icacls code.txt /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null

.\bin\coglink-client.exe init \
  --config config\client.yaml \
  --enrollment-code-file code.txt
```

成功后：

- `client.yaml` 写入 `node_id` / `client_token`，权限 `0600`
- `code.txt` 被删除
- 同一个 code 再使用会返回 401
- 不要把 `client.yaml` 复制到另一台终端

## 4. 验证

```bash
./bin/coglink-client doctor --config config/client.yaml
```

期望：

```text
MCP 工具面：17 个工具
结论：ok
```

再让 Agent 调一次 `sync_status()`：

返回的 `node_id` 应该等于 `client.id`，并且每台终端不同。

## 5. 常见错误

| 现象 | 原因 | 处理 |
|---|---|---|
| HTTP 401 / 登记码无效、已使用或已过期 | code 被用过、过期或输错 | 重新签发新 code；不要重试旧 code |
| HTTP 400 / E_INVALID_PARAMS | 包版本或请求不匹配 | 确认使用对应 center 的 1.4.2 通用包 |
| 兑换成功但 `sync_status` / KB HTTP 401，WS 正常 | center 有多个 client，本机 client 低于 1.4.2 不带 `X-CogLink-Node-Id`；或该 client 已被管理员停用/删除 | 升级到 1.4.2 包；过渡期由管理员临时开 `compat_client_scan`；确认 `/admin/clients` 里该节点为启用 |
| TLS / 无法连接 | 包内 CA 与站点不匹配，或网络不通 | 重新拿对应站点的包，检查网络和 public_url |
| 已有非占位身份 | 配置里已有另一台终端的身份 | 不要覆盖；确认要替换时才加 `--force` |
| 17 tools 不出现 | MCP 未写入或宿主未重启 | 看 `install-result`，重启/重载宿主 |

## 6. 生命周期

- code 签发后只显示一次，center 只保存哈希。
- code 只能兑换一次。
- code 过期不会自动续期；重新签发。
- 丢失 code 不能找回；重新签发即可。
- 一个终端一个 node；需要多台终端就签发多个 code。

## 7. 和 kit 的关系

- **code 不放进 kit**。
- kit 只包含 MCP、Skill、安装文档、`KIT-INFO.txt`、`KIT-SHA256SUMS`。
- code 单独安全传递；Agent 安装时再写入 `code.txt`。
- kit 里的 `KIT-INFO.txt` 只有 site/center_id/public_url/version，不含 code/token。

相关文档：

- [agent-client-install.md](agent-client-install.md)
- [agent-kit.md](agent-kit.md)
- [client-使用说明.md](client-使用说明.md)
