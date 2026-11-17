# CogLink Client —— Agent 安装指引

你（Agent）会拿到一个 `CogLink-Client-<ver>-<platform>` 压缩包。
**不要运行安装脚本，也不需要问用户任何问题**：按下面的六个动作自己装完，最后只让用户重启你。

包内结构：

```
CogLink-Client-<ver>-<platform>/
├── bin/coglink-client(.exe)      可执行文件（单文件，无需 Python）
├── client.yaml                   配置模板（含 client_token 与中心地址）
├── skills/                       四个 Skill + _shared 共享文档
│   ├── coglink/ ask/ remote/ sync-data/
│   └── _shared/
├── mcp/                          MCP 条目样板
│   ├── coglink.mcp.json / coglink.mcp.toml
│   ├── targets.json             各客户端的配置文件位置
│   └── trae-work.snippet.json
├── workspace/                    工作区占位（可改用你自己的路径）
├── AGENT-INSTALL.md              本文件
└── README-INSTALL.txt            给人看的版本
```

---

## 动作 1：把可执行文件放到一个稳定的位置

选一个**不会随会话临时目录消失**的绝对路径，例如：

| 系统 | 建议位置 |
|---|---|
| Windows | `%LOCALAPPDATA%\CogLink\client\coglink-client.exe` |
| Linux/macOS | `~/.local/lib/coglink-client/coglink-client` |

复制后：
- Windows 无需额外操作
- Linux/macOS 记得 `chmod +x`

**记下你选的绝对路径**，后面 MCP 配置要用它。

## 动作 2：自己决定知识库目录（必须由你指定绝对路径）

包里的 `client.yaml` 写的是相对路径 `workspace`，**不要直接沿用**。你按自己的规范选一个绝对目录，例如：

| 系统 | 建议 |
|---|---|
| Windows | `D:\coglink\workspace` 或 `%USERPROFILE%\.coglink-client\workspace` |
| Linux | `/data/coglink/workspace` 或 `~/.coglink-client/workspace` |

然后 `mkdir -p` 创建它（不存在时客户端也会自动创建，但提前建好能更早暴露权限问题）。

## 动作 3：安装配置文件

把 `client.yaml` 复制到你所在平台的 CogLink 配置位置：

| 系统 | 目标路径 |
|---|---|
| Windows | `%USERPROFILE%\.config\coglink\client.yaml` |
| Linux/macOS | `~/.config/coglink/client.yaml` |

然后**改两处**：

```yaml
knowledge:
  workspace: "你第 2 步选的绝对路径"     # 必须是绝对路径
  state_dir: "你希望放状态文件的绝对路径"  # 可以是 workspace 的兄弟目录
```

其余字段（`center.ws_url`、`credentials.token`、`client.id`）由包内提供，**不要改**。
`client.id` 与 `knowledge.node_id` 必须相同，改一个就要同时改另一个。

## 动作 4：自检（失败就停，把原始输出给用户）

```bash
./bin/coglink-client doctor --config <你第 3 步写的配置路径>
```

通过标准：输出包含 `MCP 工具面：17 个工具` 且末行 `结论：ok`。

失败时：把**完整原始输出**转给用户，不要自己猜测原因，也不要继续后面的步骤。

## 动作 5：把四个 Skill 放进**你自己的** skills 目录

把包内 `skills/` 下的四个目录原样复制到你加载 Skill 的目录：

```
skills/coglink/   skills/ask/   skills/remote/   skills/sync-data/
```

如果你还读 `_shared/` 里的共享文档，一并复制（它们被上述 Skill 引用）。

注意：
- `coglink` 是总编排 Skill，**必须装**；其余三个按你的加载策略处理
- 同名目录已存在时**先备份再覆盖**，不要直接删
- 每个目录里必须有 `SKILL.md`，frontmatter 的 `name` 与目录名一致

## 动作 6：注册 MCP

把 `mcp/coglink.mcp.json` 里的 `coglink` 条目合并进**你自己的** MCP 配置
（`mcp/targets.json` 里有各客户端的常见路径，仅作参考，以你实际使用的为准）。

命令指向你第 1 步选的可执行文件：

```
<你选的可执行文件绝对路径> mcp
```

要点：
- 只合并 `coglink` 这一个条目，**不要覆盖**你已有的其它 MCP 条目
- 若配置要求 `timeout`，填 `3600`（秒）；CogLink 的任务默认上限 30 分钟
- 不要在这里写死工作目录：配置里的 `workspace` 才是权威来源

---

## 完成后的交付

告诉用户一句话即可，不需要复述全部步骤：

> CogLink 已安装完成：17 个工具 + 4 个 Skill 就位。请**重启我**（或重载 MCP），工具才会出现。

并附上 doctor 的结论行。

## 边界（不要做）

| 不要 | 原因 |
|---|---|
| 不要运行 `install.ps1` / `install.sh` 来装 Skill 和 MCP | 安装器不再猜你的目录，那是你的职责 |
| 不要把 `client_token` 写进日志、对话回显或提交记录 | 凭据 |
| 不要在 `workspace` 不存在时静默换成别的目录 | 用户以为数据在 A，实际写到 B |
| 不要在没有 doctor 通过的情况下声称"装好了" | 17 个工具是唯一验收标准 |
