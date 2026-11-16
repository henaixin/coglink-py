# Agent 安装指引（client）

你（Agent）拿到一个 `CogLink-Client-<ver>-<platform>` 压缩包。**装它只需要一条命令**，
装完会打印一段总结，直接转给用户即可——不要再问「是否完整安装」「要不要更新」「skill 怎么装」。

## 安装（一条命令，可重复执行）

```bash
tar xzf CogLink-Client-*.tar.gz && cd CogLink-Client-*-linux-* && bash ./install.sh
```
```powershell
Expand-Archive CogLink-Client-*.zip -DestinationPath . ; cd CogLink-Client-*-windows-* ; powershell -ExecutionPolicy Bypass -File .\install.ps1
```

可选参数：`--skills-dir <path>`  `--force-config`（Windows 为 `-SkillsDir <path>`、`-ForceConfig`）。

安装脚本做六件事：读旧状态 → 装二进制 → 装配置 → 装 Skill → 写状态 → 用新二进制跑 `doctor`。

### 三个问题，看输出就能答

```
CogLink Client 1.0.0
  mode        : upgrade (0.9.0 -> 1.0.0)
  binary      : ~/.local/lib/coglink-client/coglink-client
  config      : ~/.config/coglink/client.yaml (kept existing)
  skills      : 4 -> ~/.claude/skills
  self-check  : MCP 工具面：17 个工具 / 结论：ok
  status      : OK
```

| 用户问 | 看哪一行 | 怎么答 |
|---|---|---|
| 是否已经装过 / 是否需要更新 | `mode` | `fresh` = 首次安装；`uptodate` = 已是最新，无需更新；`upgrade (X -> Y)` = 从 X 升到了 Y |
| Skill 怎么装 / 装到哪了 | `skills` | 已经装好，`N -> <目录>`；默认 `~/.claude/skills`，每个 Skill 一个子目录 |
| 装成功了吗 | `self-check` + `status` | `status: OK` 即成功；失败见下 |

- **重复执行是安全的（幂等）**：同一版本的包再跑一次只会显示 `mode: uptodate`，不会重复安装或破坏已有配置。
- 已有 `client.yaml` **默认保留**（`config` 行显示 `kept existing`）；确需覆盖才加 `--force-config`。
- Skill 是无状态文档，**每次覆盖**；二进制在 `upgrade` 时保留旧版为 `.bak`。

### 失败时

脚本以非 0 退出，stderr 里有原始错误。请**把 `self-check` 那行的原文（以及脚本已经打印的失败输出）转给用户，
不要自己猜原因、也不要自行改配置或重试其它步骤**。修复后再跑一次同一条命令即可。

## 装完注册到你自己（MCP）

安装后的二进制在：

```
~/.local/lib/coglink-client/coglink-client                        # Linux/macOS
%LOCALAPPDATA%\CogLink\client\coglink-client.exe                  # Windows
```

把它合并进你的 MCP 配置，命令为：

```
~/.local/lib/coglink-client/coglink-client mcp --config ~/.config/coglink/client.yaml
%LOCALAPPDATA%\CogLink\client\coglink-client.exe mcp --config %USERPROFILE%\.config\coglink\client.yaml
```

或让程序自己写：`coglink-client install-mcp --target <你的名字>`。
写入后**需要重启你的 MCP 连接**才能看到新工具。

## 首次同步知识库

依次调用三个工具：

1. `sync_download` —— 拉镜像（首次全量）
2. `kb_reindex` —— 建本地索引（**要求 `workspace/` 目录存在**，安装后在包的 `workspace/`）
3. `kb_search` —— 之后是纯本地检索

## 能力边界（别承诺做不到的事）

| 能做 | 不能做 |
|---|---|
| `kb_search` / `kb_read` / `kb_outline` / `kb_backlinks` | 执行命令（`ljb_exec` 未实现） |
| `ljb_devices` / `ljb_connect` / `ljb_session` | SSH / HTTP 请求（未实现） |
| `sync_download` / `sync_submit` / `sync_status` | 修改已发布的知识库版本 |

## 常见失败

| 现象 | 处理 |
|---|---|
| `配置无效` | `~/.config/coglink/client.yaml` 不合法；删掉或加 `--force-config` 用包内配置重装 |
| `凭据无效` | client_token 被撤销，找管理员新建节点 |
| `kb_search` 零命中 | 没跑 `sync_download` + `kb_reindex` |
| 看不到 17 个工具 | MCP 条目没生效，重启你的 MCP 连接 |
| `self-check` 非 `结论：ok` | 原样转给用户，不要自行修配置 |

## 落点一览

| 内容 | Linux/macOS | Windows |
|---|---|---|
| 状态 | `~/.coglink-client/install.json` | `%USERPROFILE%\.coglink-client\install.json` |
| 二进制 | `~/.local/lib/coglink-client/` | `%LOCALAPPDATA%\CogLink\client\` |
| 配置 | `~/.config/coglink/client.yaml` | `%USERPROFILE%\.config\coglink\client.yaml` |
| Skill | `~/.claude/skills/<name>/` | `%USERPROFILE%\.claude\skills\<name>\` |
