# CogLink Client 使用说明（一次性登记码）

适用版本：**1.4.1** 起。通用 MCP 包不再内含某个终端固定的 `client_token`；
每台终端用 center 管理员签发的一次性登记码换取自己的身份与令牌。

Agent 自助安装与使用：

- [Agent 客户端安装说明](agent-client-install.md)
- [Agent 客户端使用说明](agent-client-usage.md)

## 1. 管理员签发登记码

在 center 主机执行（在 center 部署目录下）：

```bash
docker compose exec -T center \
  coglink-center create-client-enrollment \
  --config /etc/coglink/center.yaml \
  --name "门店 A-收银机" \
  --ttl-hours 24 \
  --json
```

输出只显示一次 `code`（形如 `client_enroll-<32 hex>`）。把 code 交给该终端，
不要发到群聊、工单或长期保存。

规则：

- **一个终端一个 code**；兑换成功后该 code 立即失效。
- code 有有效期，默认和 `--ttl-hours` 一致；过期、重复使用或输错都返回 401。
- 兑换得到的 `client_token` 是终端自身的凭据，**永不分享**，也不写入 MCP 配置。

## 2. 解压通用 MCP 包

下载 `CogLink-Client-MCP-<version>-<platform>.zip`，整包解压到目标目录。
Linux 先给二进制执行权限：

```bash
unzip CogLink-Client-MCP-1.4.1-linux-x86_64.zip
cd CogLink-Client-MCP-1.4.1-linux-x86_64
chmod +x bin/coglink-client
```

Windows 解压后使用 `bin\coglink-client.exe` 即可。

包内 `config/client.yaml` 的身份字段是 `__enroll__` 占位符，这是正常的；
不要手工填 code 或 token。

## 3. 用 code 初始化

先把 code 写入一个临时文件（不要让 code 出现在命令行历史里），再执行 `init`。
成功后 `init` 会写回 `client.yaml`（权限 `0600`）并删除 code 文件。

Linux / macOS：

```bash
printf '%s\n' 'client_enroll-<32 hex>' > code.txt
chmod 600 code.txt
./bin/coglink-client init \
  --config config/client.yaml \
  --enrollment-code-file code.txt
```

Windows PowerShell：

```powershell
Set-Content -Encoding ascii -Path code.txt -Value 'client_enroll-<32 hex>'
.\bin\coglink-client.exe init `
  --config config\client.yaml `
  --enrollment-code-file code.txt
```

如果目标配置已有真实身份，`init` 会拒绝覆盖；确认要替换该终端身份时才加 `--force`。

## 4. 自检、安装 MCP、启动宿主

```bash
./bin/coglink-client doctor --config config/client.yaml
```

期望看到 `结论：ok` 和 **17 个工具**。然后让宿主 Agent 合并 MCP 条目：

```bash
./bin/coglink-client install-mcp \
  --prefix "$PWD" \
  --binary "$PWD/bin/coglink-client" \
  --config "$PWD/config/client.yaml" \
  --result-dir "$PWD/install-result"
```

Windows 把路径换成 `$PWD\...` 并把二进制换成 `coglink-client.exe`。宿主 Agent
（WorkBuddy、Cursor、Claude 等）重启后应能看到名为 `coglink` 的 MCP server；
启用它，宿主会以 `coglink-client mcp --config ...` 拉起连接。

排障时可前台启动同一入口：

```bash
./bin/coglink-client mcp --config config/client.yaml
```

## 5. Skill 包（可选）

`CogLink-Client-Skill-<version>.zip` 只提供 Agent 使用说明与流程模板，不参与连接。
需要时按宿主 Skill 目录解压安装；不装也能正常使用 17 个 MCP 工具。

## 6. 常见错误

| 现象 | 处理 |
|---|---|
| HTTP 401 / 登记码无效、已使用或已过期 | 向管理员重新签发；不要复用旧 code 或复制 `client.yaml` 到另一台终端 |
| HTTP 400 | 确认 client 包版本与 center 匹配，重新下载该 center 的通用包 |
| 无法连接 / TLS 失败 | 检查 `center.api_url`、网络，以及包内 CA 是否来自目标 center |
| 已有非占位身份 | 这是另一台终端的配置；不要覆盖。确需替换时由管理员确认后加 `--force` |
