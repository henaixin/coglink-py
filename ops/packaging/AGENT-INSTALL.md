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
| Linux/macOS | `~/.local/lib/coglink-client/coglink-client` |

Linux/macOS 记得 `chmod +x`。**记下这个绝对路径**，第 4 步要用。

## 第 2 步：选配置落点

从包内取配置 `config/client.yaml`（macOS v1 开发包为包根的 `client.yaml`）。二选一——

- 用户级：`~/.config/coglink/client.yaml`（Linux/macOS）、`%APPDATA%\coglink\client.yaml`（Windows）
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

**要这台机器自己的身份**（别跟别人共用包里那套）：不要在安装机上生成——凭据必须先在
center 侧落库，凭空造的随机值连不上。正确做法是在 center 部署目录重跑一次生成脚本，
再把这台机器配成拿到的那份配置：

```bash
# 在 center 主机上（会改写该目录的 center.yaml / client.yaml / edge.yaml）
bash gen-secrets.sh --center-yaml ./center.yaml \
    --client-yaml ./client.yaml --edge-yaml ./edge.yaml --data-dir ./data
# 然后重启 center（把 tokens.* 同步进库），把新的 client.yaml 拷给这台机器
```

默认输出只显示 `client_id`、写入路径和状态说明；`client_token` / `edge_token` 隐藏，
`admin_password` 不打印。生成的值仍写进三份 yaml；给了 `--data-dir` 时另存
`data/credentials.txt`（0600，含生成值）。

需要在终端查看明文时显式加 `--show-secrets`；需要机器读取时用 `--json`
（一行 JSON，含 `client_token` / `edge_token`）。两者都是显式选择，默认不会输出；
不要把带凭据的输出贴进日志或 CI。

重复执行会轮换，**已发出的旧配置立即失效**；`install.sh` 在容器运行中不会自动轮换，
单独跑脚本时请自己确认这点。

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
