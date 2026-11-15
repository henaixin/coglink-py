# Agent 安装指引（client）

你（Agent）拿到一个 `CogLink-Client-<ver>-<platform>` 压缩包。按下面步骤装，装完自检。

## 1. 解压

```bash
tar xzf CogLink-Client-*.tar.gz     # Linux
```
```powershell
Expand-Archive CogLink-Client-*.zip -DestinationPath .   # Windows
```

## 2. 放配置

配置在包内 `client.yaml`，需要放到固定位置：

| 系统 | 目标路径 |
|---|---|
| Linux/macOS | `~/.config/coglink/client.yaml` |
| Windows | `%USERPROFILE%\.config\coglink\client.yaml` |

## 3. 自检（必须做，失败就停）

```bash
./bin/coglink-client doctor          # Linux
bin\coglink-client.exe doctor        # Windows
```

**通过标准**：输出包含 `MCP 工具面：17 个工具` 且末行 `结论：ok`。
不通过时把完整输出报给用户，不要继续下一步。

## 4. 注册到你自己

把 `mcp/coglink.mcp.json` 里的 `coglink` 条目合并进你的 MCP 配置，
命令指向：

```
<包目录>/bin/coglink-client mcp     # Linux
<包目录>\bin\coglink-client.exe mcp # Windows
```

或让程序自己写：`coglink-client install-mcp --target <你的名字>`。
写入后**需要重启你的 MCP 连接**才能看到新工具。

## 5. 首次同步知识库

依次调用三个工具：

1. `sync_download` —— 拉镜像（首次全量）
2. `kb_reindex` —— 建本地索引（**要求 `workspace/` 目录存在**，包里已有）
3. `kb_search` —— 之后是纯本地检索

## 6. 能力边界（别承诺做不到的事）

| 能做 | 不能做 |
|---|---|
| `kb_search` / `kb_read` / `kb_outline` / `kb_backlinks` | 执行命令（`ljb_exec` 未实现） |
| `ljb_devices` / `ljb_connect` / `ljb_session` | SSH / HTTP 请求（未实现） |
| `sync_download` / `sync_submit` / `sync_status` | 修改已发布的知识库版本 |

## 常见失败

| 现象 | 处理 |
|---|---|
| `配置无效` | 第 2 步路径不对，或文件不是 `client.yaml` |
| `凭据无效` | client_token 被撤销，找管理员新建节点 |
| `kb_search` 零命中 | 没跑 `sync_download` + `kb_reindex` |
| 看不到 17 个工具 | MCP 条目没生效，重启你的 MCP 连接 |
