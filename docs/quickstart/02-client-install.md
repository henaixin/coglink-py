# 02 · client 安装（一步步照做）

client 装在「要干活的那台电脑」上，它不是服务，是被 MCP 客户端（Pi / Claude Desktop 之类）拉起来的进程。

## 你需要先准备好

- 目标机器的架构：Linux `x86_64`、macOS `arm64`/`x86_64`、Windows `x86_64`
- Linux 目标机 **glibc ≥ 2.28**（`ldd --version | head -1` 查看）
- 能访问 center 的地址（`https://<center 主机>:<端口>`）
- center 已经装好，并且你有管理页账号

## 第 1 步：下载

在 Releases 页找到 `client-v<版本>`，下两个包：

- `CogLink-Client-MCP-<版本>-<平台>.zip`（主程序，按你的平台选）
- `CogLink-Client-Skill-<版本>.zip`（Skill，供助手识别 `/ask` 等指令）

## 第 2 步：校验

```bash
sha256sum -c SHA256SUMS
```

（把两个 zip 与 `SHA256SUMS` 放同一目录；只校验你下的那几个文件也可以。）
预期：全 `OK`。

## 第 3 步：解压到固定位置

```bash
mkdir -p ~/.local/opt
unzip CogLink-Client-MCP-<版本>-linux-x86_64.zip -d ~/.local/opt
```

解压后目录结构（不要打散）：

```
CogLink-Client-MCP-<版本>-linux-x86_64/
├── bin/coglink-client
├── config/client.yaml
├── certs/coglink-center-ca.crt
├── manifest.json
└── SHA256SUMS
```

Windows：解压到 `%LOCALAPPDATA%\CogLink\` 之类固定目录，主程序是 `bin\coglink-client.exe`。

## 第 4 步：先验证能不能跑

```bash
~/.local/opt/CogLink-Client-MCP-<版本>-linux-x86_64/bin/coglink-client --version
```

预期：打印版本号。若报 `GLIBC_2.xx not found`，说明目标机太旧，**换一台 ≥ glibc 2.28 的机器**，不要试图在旧机上凑。

## 第 5 步：确认 client.yaml 里的 center 信息

打开 `config/client.yaml`，检查这三处（模板已按你的 center 填好，一般不用改）：

```yaml
tokens:
  client_id: "..."      # 客户端身份，包内已带
server:
  public_url: "https://<center 主机>:<端口>"
```

> `client_token` 由 center 平台侧生成/登记，不在安装包里，也不需要你手填。

## 第 6 步：把 client 注册成 MCP 服务

在你用的 MCP 客户端配置里加一段（路径改成你机器上的真实路径）：

```json
{
  "mcpServers": {
    "coglink": {
      "command": "/home/<你的用户名>/.local/opt/CogLink-Client-MCP-<版本>-linux-x86_64/bin/coglink-client",
      "args": ["mcp", "--config", "/home/<你的用户名>/.local/opt/CogLink-Client-MCP-<版本>-linux-x86_64/config/client.yaml"]
    }
  }
}
```

Windows 把 `command` 换成 `.exe` 的绝对路径，注意 JSON 里反斜杠要写成 `\\`。

重启 MCP 客户端，看它的服务列表里出现 `coglink` 即成功。

## 第 7 步：装 Skill（可选，但建议）

```bash
unzip CogLink-Client-Skill-<版本>.zip -d ~/.pi/agent/skills/
```

（目录按你所用助手的 Skill 目录调整。）装好后在会话里输入 `/ask` 之类才能触发对应 Skill。

## 数据落在哪

| 平台 | 配置 | 数据（知识库索引、任务、日志） |
|---|---|---|
| Linux | `~/.config/coglink/client.yaml` | `~/.local/state/coglink/` |
| macOS | `~/Library/Application Support/CogLink/` | `~/Library/Application Support/CogLink/state/` |
| Windows | `%APPDATA%\CogLink\client.yaml` | `%LOCALAPPDATA%\CogLink\` |

首次运行会在这两处建目录；删掉数据目录等于清空本地知识库缓存（会重新从 center 拉）。

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `GLIBC_2.xx not found` | 系统太旧 | 换 ≥ glibc 2.28 的机器/镜像 |
| 进程起来了但连不上 center | 地址/端口不通或被防火墙挡 | `curl -k https://<center>:<端口>/admin/login` 试通 |
| 证书校验失败 | 用了自签证书但 CA 不匹配 | 确认 `certs/coglink-center-ca.crt` 与 center 当前证书一致 |
| 改了 yaml 不生效 | 环境变量 `COGLINK_CONFIG` 指到别处 | `echo $COGLINK_CONFIG`，或用 `--config` 显式指定 |
| MCP 客户端里看不到 coglink | JSON 写错（反斜杠、逗号） | 用 JSON 校验器过一遍，`command` 必须是绝对路径 |
