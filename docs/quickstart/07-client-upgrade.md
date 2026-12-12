# 07 · client 升级（换新 center / 新 CA）

旧 client 连新 center 报 `SSL: CERTIFICATE_VERIFY_FAILED` 或握手失败时看这篇。
两种情况都适用：

- **只换包**：center 升级了，CA 没变 → 换 2.1.0 包即可
- **换 CA**：center 换了证书 → 必须换带新 CA 的 2.1.0 包，旧包连不上

## 先确认是不是 CA 的问题

```bash
OLD=~/.local/opt/CogLink-Client-MCP-2.0.0-linux-x86_64
$OLD/bin/coglink-client doctor --config "$OLD/config/client.yaml"
```

| doctor 输出 | 含义 | 做法 |
|---|---|---|
| `client_token：已配置`，工具枚举成功 | 链路正常 | 只需要正常升级包 |
| `[SSL: CERTIFICATE_VERIFY_FAILED]` | 新 center 的 CA 与旧包不符 | 按本文换包 |
| `401` / `invalid client token` | 客户端记录在 center 上没了 | 换包后重新登记（第 6 步） |
| 连接超时 | 地址/端口/防火墙 | 先按 02 篇排障，不是升级问题 |

## 第 1 步：备份（回滚要用）

```bash
OLD=~/.local/opt/CogLink-Client-MCP-2.0.0-linux-x86_64
cp -a "$OLD/config/client.yaml" ~/client.yaml.pre-2.1.0
cp -a ~/.local/state/coglink ~/coglink-state.pre-2.1.0
ls -l ~/client.yaml.pre-2.1.0 ~/coglink-state.pre-2.1.0
```

第一份是身份与令牌，第二份是本地任务库/知识库缓存。**两份都要有，回滚才完整。**

## 第 2 步：下载并解压 2.1.0

```bash
mkdir -p ~/Downloads/coglink-client
cd ~/Downloads/coglink-client
gh release download client-v2.1.0 --repo henaixin/coglink-py \
  --pattern "CogLink-Client-MCP-2.1.0-linux-x86_64.zip" \
  --pattern "SHA256SUMS"

sha256sum -c --ignore-missing SHA256SUMS
unzip -q CogLink-Client-MCP-2.1.0-linux-x86_64.zip -d ~/.local/opt
NEW=~/.local/opt/CogLink-Client-MCP-2.1.0-linux-x86_64
"$NEW/bin/coglink-client" --version
```

预期打印 `2.1.0`。

> 新包里已经带**当前站点 CA**（`certs/coglink-center-ca.crt`）和对应的
> `center.ca_pem`，所以换 CA 不需要手工改证书。

## 第 3 步：把登记身份迁到新配置（不重新登记）

新包里的 `client.yaml` 是占位身份（`__enroll__` + 空 token）。把旧配置里的
身份和令牌搬过去，`center` 段（含新 CA）**保持新包的**。

> 下面这段需要本机 `python3` 带 PyYAML：先跑 `python3 -c 'import yaml'` 确认，
> 报错就 `pip install --user pyyaml` 再执行。

```bash
python3 - <<'PY'
from pathlib import Path
import yaml

old_path = Path.home() / ".local/opt/CogLink-Client-MCP-2.0.0-linux-x86_64/config/client.yaml"
new_path = Path.home() / ".local/opt/CogLink-Client-MCP-2.1.0-linux-x86_64/config/client.yaml"

old = yaml.safe_load(old_path.read_text(encoding="utf-8"))
new = yaml.safe_load(new_path.read_text(encoding="utf-8"))

new["client"]["id"] = old["client"]["id"]
new["client"]["name"] = old["client"]["name"]
new["knowledge"]["node_id"] = old["knowledge"]["node_id"]
new["credentials"] = old["credentials"]

new_path.write_text(
    yaml.safe_dump(new, allow_unicode=True, sort_keys=False),
    encoding="utf-8",
)
new_path.chmod(0o600)
print("身份已迁移：", new["client"]["id"])
PY
```

> `--force` 重新 init 也会得到新令牌，但那会在 center 上多一条客户端记录，
> 旧记录还得手工吊销。**能迁就迁，不要图省事重登记。**

## 第 4 步：确认数据目录

新配置默认沿用同一路径：

```
~/.local/state/coglink/
```

所以 `tasks.db`、`workspace/`、历史日志都还在，**不用搬**。

只有旧配置改过 `knowledge.state_dir`（或 `knowledge.workspace`）时才需要处理：

```bash
grep -n "state_dir\|workspace" ~/client.yaml.pre-2.1.0 "$NEW/config/client.yaml"
```

两边不一致时，把**旧值**写进新配置，再把旧状态目录整体拷到新路径，避免丢历史。

## 第 5 步：自检

```bash
"$NEW/bin/coglink-client" doctor --config "$NEW/config/client.yaml"
```

逐项应为：

- `center.ws_url：wss://42.4.50.11:8083/ws/v1/client`
- `client_token：已配置`
- `tasks.db 可用`
- MCP 工具面枚举成功（说明新 CA 与令牌都通了）

这一步**必须真的连上 center**；只看到本地路径通过不算完成。

## 第 6 步：登记失效时重新兑换（可选）

仅当 doctor 报 `401` / 令牌已吊销时：

1. 管理页 → 客户端 → 对应客户端 → **签发激活码**
2. 写入临时文件：

   ```bash
   install -m 600 /dev/null ~/coglink-enroll.txt
   vi ~/coglink-enroll.txt
   ```

3. 兑换（会覆盖配置里的身份与令牌）：

   ```bash
   "$NEW/bin/coglink-client" init \
     --enrollment-code-file ~/coglink-enroll.txt \
     --config "$NEW/config/client.yaml" \
     --force
   ```

4. 再跑第 5 步。

> `--force` 之前务必确认第 1 步的备份在。它会重写 `client.yaml`。

## 第 7 步：切到新程序

改 MCP 客户端配置里的两处路径（`command` 与 `args` 中的 `--config`）：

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

重启 MCP 客户端，随便调一个只读工具（例如列出设备）验证。

**旧目录先别删**，等下面观察到稳定再删。

## 第 8 步：回滚（可执行）

触发条件：新包启动失败、工具面缺项、连不上且第 5 步无法通过。

```bash
OLD=~/.local/opt/CogLink-Client-MCP-2.0.0-linux-x86_64

# 1) 恢复旧配置（含旧令牌）
cp -a ~/client.yaml.pre-2.1.0 "$OLD/config/client.yaml"
chmod 600 "$OLD/config/client.yaml"

# 2) 恢复旧状态（仅当新包写过 state 目录）
rm -rf ~/.local/state/coglink
cp -a ~/coglink-state.pre-2.1.0 ~/.local/state/coglink

# 3) 把 MCP 配置里的 command / --config 改回 $OLD 下的路径
#    然后重启 MCP 客户端

# 4) 验证旧客户端还能连
"$OLD/bin/coglink-client" doctor --config "$OLD/config/client.yaml"
```

如果回滚后仍报证书错误，说明 **center 已经换了 CA，旧包不可能再连上**；
这时不要继续回滚，按第 2～5 步把 2.1.0 修通。

## Windows 差异

- 包名 `CogLink-Client-MCP-2.1.0-windows-x86_64.zip`，主程序 `bin\coglink-client.exe`
- 安装目录建议 `%LOCALAPPDATA%\CogLink\`
- 状态目录与日志也在 `%LOCALAPPDATA%\CogLink\`
- 迁移身份的命令相同，把 `Path.home()` 换成你的用户目录即可

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `CERTIFICATE_VERIFY_FAILED` | 旧包 CA 与新 center 不符 | 换 2.1.0 包（本文） |
| `配置已有非占位客户端身份` | 对已 init 的配置再 init | 加 `--force`，先备份 |
| doctor 通过但 MCP 里工具没变 | MCP 进程还在用旧路径 | 重启 MCP 客户端，确认 JSON 两处路径都改了 |
| 历史任务/知识库不见了 | 新配置的 `state_dir` 指到了别处 | 按第 4 步对齐 `state_dir` 并拷回状态目录 |
| 重新登记后 center 出现两条客户端 | 用了 `--force` 重新 init | 在管理页吊销旧记录 |
| Windows 下配置读不到 | 用了相对路径 | `--config` 用绝对路径，反斜杠在 JSON 里写 `\\` |
