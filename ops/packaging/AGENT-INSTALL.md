# CogLink Client —— Agent 安装指引

你（Agent）拿到的是 `coglink-client-<版本>-<平台>.zip`。
**不要找安装脚本，也没有安装脚本**：按下面五步自己装完，最后只让用户重启你。

包内结构：

```
coglink-client-<版本>-<平台>/
├── bin/coglink-client(.exe)   可执行文件（单文件，无需 Python）
├── config/client.yaml         唯一配置文件（中心地址 + client_token）
├── skills/                    六个 Skill + _shared 共享文档
├── certs/coglink-center-ca.crt  center 自签 CA（启动时自动并入信任链，无需手工导入）
├── mcp/                       MCP 条目样板与各客户端落点
├── LICENSE / THIRD-PARTY-NOTICES.md
└── AGENT-INSTALL.md           本文件
```

## 第 1 步：把可执行文件放到稳定位置

| 系统 | 建议位置 |
|---|---|
| Windows | `%LOCALAPPDATA%\CogLink\client\coglink-client.exe` |
| Linux | `~/.local/lib/coglink-client/coglink-client` |

Linux 记得 `chmod +x`。**记下这个绝对路径**，第 4 步要用。

## 第 2 步：选配置落点

从包内取配置 `config/client.yaml`。二选一——

- 用户级：`~/.config/coglink/client.yaml`（Linux）、`%APPDATA%\coglink\client.yaml`（Windows）
- 项目级：项目根目录 `./client.yaml`

**优先级**：`--config` > `$COGLINK_CONFIG` > 包内自带 > `~/.config`。
不确定就放用户级，最省事。

## 第 3 步：核对配置（只有这几个键关键）

```yaml
client:
  id: "..."        # 必须等于 center 里这个 client 的 entity_id
  name: "..."
center:
  ws_url: "wss://<center>:<端口>/ws/v1/client"
  api_url: "https://<center>:<端口>/api/v1"
  tls_verify: true          # center 用自签证书时，把 CA 装进系统信任库
knowledge:
  node_id: "..."            # 必须等于 client.id
credentials:
  token_store: "inline"
  token: "..."              # center 签发的 client_token
```

自检：

```bash
coglink-client doctor --config <配置路径>
```

最后一行必须是 `结论：ok`。

**要这台机器自己的身份**，请在 center 平台为它签发登记码，再用登记码初始化 client。
`gen-secrets.sh` 生成用于部署的客户端 ID 与 edge 登记令牌。它的 `--json` 输出包含
`client_id` 和 `edge_token`。

## 第 4 步：装 Skill

把包内 `skills/` 下的目录复制到你的 Skill 目录（例如 `~/.claude/skills/` 或
`~/.config/<agent>/skills/`），`_shared/` 一并复制。
六个 Skill：`coglink`、`ask`、`remote`、`crip`、`sync-data`、`_shared`。

## 第 5 步：写 MCP 条目

`mcp/` 里有三种格式的样板（`coglink.mcp.json` / `.toml` / `trae-work.snippet.json`），
按你的宿主选择一份，把 `command` 改成第 1 步记下的绝对路径，参数带上
`--config <第 2 步的配置路径>`。`mcp/targets.json` 给了各客户端的配置文件位置。

写完后确认工具面是 **17 个**：

```
ljb_connect ljb_disconnect ljb_session ljb_devices ljb_call
kb_search kb_outline kb_read kb_backlinks kb_status kb_extract kb_reindex
sync_status sync_submit sync_download sync_list_submissions sync_get_submission
```

## 完成标准

- `doctor` 输出 `结论：ok`
- MCP 工具面 17 个
- 让用户重启你，之后 `sync_status` 能返回中心端版本

## 常见错误

| 现象 | 处理 |
|---|---|
| `凭据无效` | `client.id` / `knowledge.node_id` 与 center 的 `entity_id` 不一致，或 token 不对 |
| `CERTIFICATE_VERIFY_FAILED` | 包内 `certs/coglink-center-ca.crt` 未被加载：确认文件随包存在且 `tls_verify: true`；仍失败时临时 `tls_verify: false` |
| `配置里没有 client_token` | 第 3 步的 `credentials.token` 没填 |
