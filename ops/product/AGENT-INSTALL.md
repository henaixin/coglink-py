# Agent 安装指引（client）

你（Agent）拿到这个 zip 后：

1. 解压
2. 跑 `install.ps1`（或 `install.sh`），不要加任何参数
3. 把输出的总结原样转给用户
4. 告诉用户：重启我（或重载 MCP），17 个工具才会出现

不需要向用户询问任何问题；安装是幂等的，失败就直接贴原始错误。

## 一条命令

```powershell
Expand-Archive CogLink-Client-*.zip -DestinationPath . ; cd CogLink-Client-*-windows-* ; powershell -ExecutionPolicy Bypass -File .\install.ps1
```
```bash
tar xzf CogLink-Client-*.tar.gz && cd CogLink-Client-*-linux-* && bash ./install.sh
```

默认行为已经包含 MCP 注册，**不要**再手工跑 `install-mcp`。

## 安装器做了什么

1. 读旧状态（`fresh` / `uptodate` / `upgrade`）
2. 装二进制
3. 装 `client.yaml`（已有配置默认保留）
4. 装 Skill
5. 写安装状态
6. 用新二进制跑 `doctor` 自检
7. 探测 Agent 配置目录，发现一个就注册一个 MCP 条目

MCP 探测顺序与目标名：

| 探测目录（存在才注册） | 传给 `install-mcp` 的 target |
|---|---|
| `%USERPROFILE%\.workbuddy`（优先） | `workbuddy` |
| `%USERPROFILE%\.pi\agent` | `pi` |
| `%USERPROFILE%\.cursor` | `cursor` |
| `%USERPROFILE%\.claude` | `claude-code` |
| `%APPDATA%\Trae\User` | `trae-work` |

Linux/macOS 侧对应 `~/.workbuddy`、`~/.pi/agent`、`~/.cursor`、`~/.claude`、`~/.trae`。

注册失败不会中断安装：该客户端在 `mcp` 行显示 `FAILED (<原因>)`，其余步骤照常完成。

## 看输出回答用户

```
CogLink Client 1.0.0
  mode        : upgrade (0.9.0 -> 1.0.0)
  binary      : ~/.local/lib/coglink-client/coglink-client
  config      : ~/.config/coglink/client.yaml (kept existing)
  skills      : 4 -> ~/.claude/skills
  mcp         : workbuddy, cursor
  self-check  : MCP 工具面：17 个工具 / 结论：ok
  status      : OK
  next        : restart WorkBuddy (or reload its MCP servers) to pick up the 17 tools
```

| 用户问 | 看哪一行 | 怎么答 |
|---|---|---|
| 是否已经装过 / 是否需要更新 | `mode` | `fresh` = 首次安装；`uptodate` = 已是最新，无需更新；`upgrade (X -> Y)` = 从 X 升到了 Y |
| Skill 怎么装 / 装到哪了 | `skills` | 已经装好，`N -> <目录>`；默认 `~/.claude/skills`，每个 Skill 一个子目录 |
| MCP 注册了吗 | `mcp` | 成功时列出客户端名；`skipped (no agent config dir found)` = 没探测到任何 Agent；`FAILED (<原因>)` = 该客户端没写成 |
| 装成功了吗 | `self-check` + `status` | `status: OK` 即成功；失败见下 |
| 接下来做什么 | `next` | 成功注册时：重启对应 Agent（或重载 MCP）；一个都没注册时：手工跑一次 `install-mcp` |

`next` 行的两种形态：

```
  next        : restart WorkBuddy (or reload its MCP servers) to pick up the 17 tools
  next        : run  coglink-client install-mcp --target <your-agent>  then restart it
```

- **重复执行是安全的（幂等）**：同一版本的包再跑一次只显示 `mode: uptodate`，不会重复安装或破坏已有配置。
- 已有 `client.yaml` **默认保留**（`config` 行显示 `kept existing`）；确需覆盖才加 `--force-config`。
- Skill 是无状态文档，**每次覆盖**；二进制在 `upgrade` 时保留旧版为 `.bak`。
- 不删除、不改写任何客户端的非 `coglink` MCP 条目；目标配置不存在时不会新建目录。

## 可选参数（一般不需要）

| 参数 | 作用 |
|---|---|
| `--no-mcp`（Windows `-NoMcp`） | 不自动注册 MCP |
| `--skills-dir <path>`（`-SkillsDir <path>`） | 改 Skill 落点 |
| `--force-config`（`-ForceConfig`） | 覆盖已有 `client.yaml` |

## 失败时

脚本以非 0 退出，stderr 里有原始错误。请**把 `self-check` 那行的原文（以及脚本已经打印的失败输出）转给用户，
不要自己猜原因、也不要自行改配置或重试其它步骤**。MCP 单个客户端失败不算安装失败，按 `mcp` 行原文转述即可。
修复后再跑一次同一条命令。

## 首次同步知识库

依次调用三个工具：

1. `sync_download` —— 拉镜像（首次全量）
2. `kb_reindex` —— 建本地索引（**要求 `workspace/` 目录存在**，安装器已创建）
3. `kb_search` —— 之后是纯本地检索

## 能力边界（别承诺做不到的事）

| 能做 | 不能做 |
|---|---|
| `kb_search` / `kb_read` / `kb_outline` / `kb_backlinks` | 执行命令（`ljb_exec` 未实现） |
| `ljb_devices` / `ljb_connect` / `ljb_session` | SSH / HTTP 请求（未实现） |
| `sync_download` / `sync_submit` / `sync_status` | 修改已发布的知识库版本 |

## 落点一览

| 内容 | Linux/macOS | Windows |
|---|---|---|
| 状态 | `~/.coglink-client/install.json` | `%USERPROFILE%\.coglink-client\install.json` |
| 二进制 | `~/.local/lib/coglink-client/` | `%LOCALAPPDATA%\CogLink\client\` |
| 配置 | `~/.config/coglink/client.yaml` | `%USERPROFILE%\.config\coglink\client.yaml` |
| Skill | `~/.claude/skills/<name>/` | `%USERPROFILE%\.claude\skills\<name>\` |
| MCP | 各客户端自己的配置目录（见上表） | 同左 |

## 还没注册上时

`mcp` 行是 `skipped (no agent config dir found)`，或用户用的 Agent 不在上表里：

```
coglink-client install-mcp --target <your-agent>
```

然后重启该 Agent。`install-mcp` 只合并已存在的配置文件，不会替客户端新建目录。
