# 02 · client 安装（一步步照做）

client 装在「要干活的那台电脑」上，它不是服务，是被 MCP 客户端（Pi / Claude Desktop 之类）
拉起来的进程。

## 你需要先准备好

- 目标机器：Linux `x86_64` 或 Windows `x86_64`（当前只发这两个平台的包）
- Linux 目标机 **glibc ≥ 2.28**（`ldd --version | head -1` 查看）
- 能访问 center：`https://42.4.50.11:8083`
- center 已经装好，并且你有管理页账号
- 一个**一次性登记码**（在管理页签发，见第 3 步）

## 第 1 步：下载

在 Releases 页找到 `client-v2.1.0`，下这些文件：

- `CogLink-Client-MCP-2.1.0-linux-x86_64.zip`（Linux x86_64）
- `CogLink-Client-MCP-2.1.0-windows-x86_64.zip`（Windows x86_64）
- `CogLink-Client-Skill-2.1.0.zip`（Skill，供助手识别 `/ask` 等指令）
- `SHA256SUMS`、`BUILD-REPORT.md`

```bash
mkdir -p ~/Downloads/coglink-client
cd ~/Downloads/coglink-client
gh release download client-v2.1.0 --repo henaixin/coglink-py \
  --pattern "CogLink-Client-MCP-2.1.0-linux-x86_64.zip" \
  --pattern "CogLink-Client-Skill-2.1.0.zip" \
  --pattern "SHA256SUMS" \
  --pattern "BUILD-REPORT.md"
```

## 第 2 步：校验

```bash
sha256sum -c SHA256SUMS
```

只下了部分文件时，用 `--ignore-missing`，但**你下载的那几个必须全部 OK**：

```bash
sha256sum -c --ignore-missing SHA256SUMS
```

## 第 3 步：在 center 上签一个登记码

管理页 → **客户端 → 新建客户端 → 签发激活码**。

- 得到的是**一次性**登记码，只显示一次，立刻复制
- 每个客户端单独签一个，方便单独吊销
- 登记码不是 `client_token`，兑换成功后即失效

把登记码写进权限 `0600` 的临时文件（只留一行，不要留空格）：

```bash
install -m 600 /dev/null ~/coglink-enroll.txt
vi ~/coglink-enroll.txt
```

## 第 4 步：解压到固定位置

```bash
mkdir -p ~/.local/opt
unzip -q CogLink-Client-MCP-2.1.0-linux-x86_64.zip -d ~/.local/opt
cd ~/.local/opt/CogLink-Client-MCP-2.1.0-linux-x86_64
```

解压后目录结构（不要打散）：

```
CogLink-Client-MCP-2.1.0-linux-x86_64/
├── bin/coglink-client
├── config/client.yaml
├── certs/coglink-center-ca.crt
├── manifest.json
└── SHA256SUMS
```

Windows：把 zip 解压到 `%LOCALAPPDATA%\CogLink\` 之类固定目录，
主程序是 `bin\coglink-client.exe`。

## 第 5 步：先验证能不能跑

```bash
./bin/coglink-client --version
```

预期：打印版本号 `2.1.0`。若报 `GLIBC_2.xx not found`，说明目标机太旧，
**换一台 ≥ glibc 2.28 的机器**，不要试图在旧机上凑。

## 第 6 步：用登记码生成身份与令牌

```bash
./bin/coglink-client init \
  --enrollment-code-file ~/coglink-enroll.txt \
  --config ./config/client.yaml
```

预期：输出 `{"ok": true, ...}`，登记码文件被自动删除。
成功后 `config/client.yaml` 里：

- `client.id` 从占位符 `__enroll__` 变成真实 `client_id`
- `credentials.token` 写入该客户端令牌
- `knowledge.node_id` 同步为 `client_id`

> `config/client.yaml` 会被改成 `0600`。**不要手工编辑令牌**；换机器/重装时重新签登记码。

## 第 7 步：自检

```bash
./bin/coglink-client doctor --config ./config/client.yaml
```

预期逐项通过：

- `配置文件：...（来源：--config）`
- `state_dir 可写`
- `tasks.db 可用`
- `client_token：已配置`
- `center.ws_url：wss://42.4.50.11:8083/ws/v1/client`
- MCP 工具面枚举成功（缺工具会列出来）

如果这里报证书错误，先确认 `config/client.yaml` 的 `center.ca_pem` 与
`certs/coglink-center-ca.crt` 是站点当前 CA（见 07 篇）。

## 第 8 步：把 client 注册成 MCP 服务

在你用的 MCP 客户端配置里加一段（路径改成你机器上的真实路径）：

```json
{
  "mcpServers": {
    "coglink": {
      "command": "/home/corerain/.local/opt/CogLink-Client-MCP-2.1.0-linux-x86_64/bin/coglink-client",
      "args": [
        "mcp",
        "--config",
        "/home/corerain/.local/opt/CogLink-Client-MCP-2.1.0-linux-x86_64/config/client.yaml"
      ]
    }
  }
}
```

Windows 把 `command` 换成 `.exe` 的绝对路径，注意 JSON 里反斜杠要写成 `\\`。

重启 MCP 客户端，看它的服务列表里出现 `coglink` 即成功。

## 第 9 步：装 Skill（可选，但建议）

```bash
unzip -q CogLink-Client-Skill-2.1.0.zip -d ~/.local/opt
SKILL_ROOT=~/.pi/agent/skills
for name in ask coglink remote crip sync-data _shared; do
  mkdir -p "$SKILL_ROOT/$name"
  cp -R ~/.local/opt/CogLink-Client-Skill-2.1.0/skills/$name/. "$SKILL_ROOT/$name/"
done
```

（`SKILL_ROOT` 按你所用助手的 Skill 目录调整。）装好后在会话里输入 `/ask` 之类
才能触发对应 Skill。

## 数据落在哪

Linux 默认（来自包内 `config/client.yaml` 的 `knowledge.*` / `logging.file`）：

| 内容 | 路径 |
|---|---|
| 程序与配置 | `~/.local/opt/CogLink-Client-MCP-2.1.0-linux-x86_64/` |
| 状态目录 | `~/.local/state/coglink/` |
| 知识库工作区 | `~/.local/state/coglink/workspace/` |
| 日志 | `~/.local/state/coglink/logs/client.log` |
| 任务库 | `~/.local/state/coglink/tasks.db` |

Windows 对应 `%LOCALAPPDATA%\CogLink\`（workspace、state、logs、tasks.db）。

首次运行会建这些目录；删掉状态目录等于清空本地知识库缓存（会重新从 center 拉）。

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `GLIBC_2.xx not found` | 系统太旧 | 换 ≥ glibc 2.28 的机器/镜像 |
| `配置已有非占位客户端身份` | 已经 init 过 | 确需重来加 `--force`；先备份 `config/client.yaml` |
| `登记码文件为空` / 无法读取 | 文件没内容或路径错 | 重新写入一行，确认权限 `0600` |
| 进程起来了但连不上 center | 地址/端口不通或被防火墙挡 | `curl -k https://42.4.50.11:8083/admin/login` 试通 |
| 证书校验失败 | 自签证书但 CA 不匹配 | 确认 `center.ca_pem` 与 `certs/coglink-center-ca.crt` 是当前 CA |
| 改了 yaml 不生效 | `COGLINK_CONFIG` 或包内配置盖住了 | `echo $COGLINK_CONFIG`，或用 `--config` 显式指定 |
| MCP 客户端里看不到 coglink | JSON 写错（反斜杠、逗号） | 用 JSON 校验器过一遍，`command` 必须是绝对路径 |
| `client_token：缺失` | 没执行 init 或配置指错 | 重新 `init`，确认 `--config` 指向同一份文件 |
