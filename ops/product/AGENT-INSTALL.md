# Agent 安装指引（client）

你（Agent）拿到这个 zip 后：

1. 解压
2. 跑 `install.ps1`（或 `install.sh`），不要加任何参数
3. 把输出的总结原样转给用户
4. **按总结末尾的 `AGENT ACTION REQUIRED` 块，自己把 Skill 与 MCP 装到你的目录里**
5. 重启自己（或重载 MCP），17 个工具和 Skill 才会出现

不需要向用户询问任何问题；安装是幂等的，失败就直接贴原始错误。

## 一条命令

```powershell
Expand-Archive CogLink-Client-*.zip -DestinationPath . ; cd CogLink-Client-*-windows-* ; powershell -ExecutionPolicy Bypass -File .\install.ps1
```
```bash
tar xzf CogLink-Client-*.tar.gz && cd CogLink-Client-*-linux-* && bash ./install.sh
```

## 职责边界（重要）

安装器**不猜任何 Agent 的目录**。它只负责机器级的东西：

1. 读旧状态（`fresh` / `uptodate` / `upgrade`）
2. 装二进制
3. 装 `client.yaml`（已有配置默认保留）
4. 建 `workspace/` 与 `logs/`
5. 写安装状态
6. 用新二进制跑 `doctor` 自检
7. 打印总结与 `AGENT ACTION REQUIRED` 块

**它不做**：把 Skill 复制进任何 Agent 的 skills 目录、修改任何 Agent 的 MCP 配置文件。

Skill 落点与 MCP 配置由**你自己**决定：你比安装器更清楚自己的 skills 目录在哪、MCP 配置长什么样、需不需要 `_shared` 文档。按块里给出的包内路径去取源文件，按你的目录规范落盘。

## 看输出做事

默认（无参数）输出：

```
CogLink Client 1.0.0
  mode        : fresh
  binary      : ~/.local/lib/coglink-client/coglink-client
  config      : ~/.config/coglink/client.yaml (installed)
  state       : ~/.coglink-client/install.json
  self-check  : MCP 工具面：17 个工具 / 结论：ok
  status      : OK

  AGENT ACTION REQUIRED
  1) copy these 4 skill folders into YOUR skills directory:
       /path/to/pkg/skills/ask
       /path/to/pkg/skills/coglink
       /path/to/pkg/skills/remote
       /path/to/pkg/skills/sync-data
     (+ _shared, if your loader reads shared docs)
  2) merge this entry into YOUR MCP config:
       /path/to/pkg/mcp/coglink.mcp.json
     command:
       /home/<user>/.local/lib/coglink-client/coglink-client mcp
  3) restart the agent so the 17 tools and the skills load
```

- `1)` 的四个目录就是 Skill 源。复制到**你的** skills 目录，保持目录名不变；`_shared/` 只有你的加载器会读共享文档时才需要。
- `2)` 的 `coglink.mcp.json` 是一个完整的 MCP 条目；把它合并进**你的** MCP 配置（不是覆盖整个文件），再把里面的 `command` 换成总结里给出的、已安装二进制的绝对路径。
- `3)` 只有重启/重载之后，17 个工具和 Skill 才会加载。

| 用户问 | 看哪一行 | 怎么答 |
|---|---|---|
| 是否已经装过 / 是否需要更新 | `mode` | `fresh` = 首次安装；`uptodate` = 已是最新；`upgrade (X -> Y)` = 从 X 升到了 Y |
| 装到哪了 | `binary` / `config` / `state` | 只装二进制、配置和状态，没有动 Agent 目录 |
| Skill 装了吗 | `AGENT ACTION REQUIRED` 第 1 条 | 安装器没装；你自己按块里的路径复制 |
| MCP 注册了吗 | `AGENT ACTION REQUIRED` 第 2 条 | 安装器没写；你自己合并条目 |
| 装成功了吗 | `self-check` + `status` | `status: OK` 即成功 |
| 二进制没换成功 | `status` 是 `PARTIAL (binary not replaced)` | 目标进程还在跑；见下 |

## 目标二进制正在运行

替换一个正在运行的二进制会失败，甚至留下半截文件。安装器检测同名进程：

```
WARNING: coglink-client is running (2 processes); asking the agent to exit is the safest upgrade path
```

命中时**不替换二进制**（也保留原来的 `.bak` 逻辑），其余步骤照常完成，最后：

```
  status      : PARTIAL (binary not replaced)
```

处理方式：请用户退出正在运行的 `coglink-client`（通常是当前 Agent 自己持有它），然后重跑同一条命令。不要强杀。

## 可选参数（一般不需要）

| 参数 | 作用 |
|---|---|
| `--skills-dir <path>`（`-SkillsDir <path>`） | 显式给才把 Skill 装到该目录 |
| `--mcp-target <name>`（`-McpTarget <name>`） | 显式给才写该 Agent 的 MCP 配置 |
| `--no-skills`（`-NoSkills`） | 不装 Skill（本来默认就不装） |
| `--no-mcp`（`-NoMcp`） | 不写 MCP（本来默认就不写） |
| `--force-config`（`-ForceConfig`） | 覆盖已有 `client.yaml` |

显式装好某一部分后，`AGENT ACTION REQUIRED` 块会只列出仍未完成的事项。

## 失败时

脚本以非 0 退出，stderr 里有原始错误。请把 `self-check` 那行的原文（以及脚本已经打印的失败输出）转给用户，
**不要自己猜原因、也不要自行改配置或重试其它步骤**。修复后再跑一次同一条命令。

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
| Skill 源 | 包内 `skills/<name>/` | 包内 `skills\<name>\` |
| MCP 片段 | 包内 `mcp/coglink.mcp.json` | 包内 `mcp\coglink.mcp.json` |
| Skill / MCP 落点 | **由 Agent 自己决定** | 同左 |

## 不装 Skill 会怎样

安装器仍然完整可用：`install.ps1` / `install.sh` 已经把二进制、配置、状态和自检都做完了。
只是你的上下文里暂时没有那四个 Skill 的操作说明，MCP 工具也不会出现——补上 `AGENT ACTION REQUIRED` 的 1 和 2，再重启即可。
