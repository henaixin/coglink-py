# 03 · edge 换 token：多数情况不用重新构建

一句话结论：**发布出来的 edge 包里没有令牌，只有占位符；换 token 只改配置文件，不重建。**
只有「连版本一起升级」时才需要重新构建。

## 先搞清楚 edge 从哪里读配置

按优先级从高到低，第一个命中的生效：

1. 命令行 `--config <路径>`
2. 环境变量 `COGLINK_CONFIG`
3. 可执行文件同目录的 `edge.yaml`
4. 包内内嵌的 `edge.yaml`（只有占位符）

**改完不生效，就是被上一层盖住了。** 例如 systemd 里写了 `--config`，你改的却是同目录文件。

配置文件最小内容（其余段保持模板完整）：

```yaml
tokens:
  edge_token: "edge_enroll-<32 位小写十六进制>"
```

权限：

```bash
chmod 600 /etc/coglink/edge.yaml
```

## 路线 A：只换注册令牌（3 分钟，不重建）

### A1. 在 center 上签一个新码

管理页 → **登记码 → 新建** → 复制得到的 `edge_enroll-<32 位小写十六进制>`（只显示一次）。

### A2. 旧码作废

管理页 → 登记码列表 → 找到旧的那个 → **吊销**。
（吊销后旧令牌立即失效；新令牌不受影响。）

### A3. 改配置文件

```bash
sudo vi /etc/coglink/edge.yaml
# 只改 tokens.edge_token 这一行
```

### A4. 重启 edge

```bash
# 用 systemd 装的：
sudo systemctl restart coglink-edge
sudo journalctl -u coglink-edge -n 50 --no-pager

# 手工启动的：
./coglink-edge --config /etc/coglink/edge.yaml
```

预期：日志出现连上 center、设备已登记（`enrolled`）字样，没有 `token` 相关错误。

### A5. 确认

管理页 → 设备列表 → 该设备**在线**，且「最后上线时间」是刚刚。

> 同一个 `device.json`（设备身份）还在，所以**不需要重新注册**、
> 也不会在 center 上多出一台重复设备。换的是「凭据」，不是「身份」。

## 路线 B：连版本一起升级才重建

### B1. 先确认流水线有 center 清单

构建只需要一份**无令牌**的 center 清单（只有 `center_id`、`server.*`、`tls.ca_pem`、`tokens.client_id`），
仓库环境里对应的 secret 名是 `CENTER_INFO_PUBLIC_B64`：

```bash
gh secret list --env center-site-b --repo henaixin/coglink-py
```

没有的话，用 center 包里的脚本生成后写入：

```bash
# 在 center 机器上
bash gen-center-info.sh --center-yaml /path/to/center.yaml --version <版本> --out center-info.yaml
base64 -w0 center-info.yaml | gh secret set CENTER_INFO_PUBLIC_B64 --env center-site-b --repo henaixin/coglink-py
```

> 这份清单**不能**含 `tokens.edge_enroll_token` / `tokens.client_token` / `tokens.admin_token`，
> 含了会被导出器直接拒绝（`center-info.tokens 必须只包含 client_id`）。这是故意的。

### B2. 派发构建

从目标 Center 的部署记录取公开 HTTPS 地址，填写包含端口的 `center_url`。

```bash
gh workflow run edge-linux.yml --ref master \
  -f version=<新版本> \
  -f center_version=<center 版本> \
  -f center_id=<26 位 center_id> \
  -f center_url='https://<目标 Center 主机>:<端口>' \
  -f environment=center-site-b

gh workflow run edge-windows.yml --ref master \
  -f version=<新版本> \
  -f center_version=<center 版本> \
  -f center_id=<26 位 center_id> \
  -f center_url='https://<目标 Center 主机>:<端口>' \
  -f environment=center-site-b
```

### B3. 等它跑完

```bash
gh run watch $(gh run list --workflow=edge-linux.yml --limit 1 --json databaseId --jq '.[0].databaseId')
```

预期：产物自动发布成 release `edge-linux-v<新版本>`，且是**非 draft**。

### B4. 校验并替换二进制

```bash
gh release download edge-linux-v<新版本> --pattern "*.zip"
sha256sum -c SHA256SUMS
unzip CogLink-Edge-<新版本>-linux-x86_64.zip -d /tmp/edge-new
sudo systemctl stop coglink-edge
sudo cp /tmp/edge-new/CogLink-Edge-<新版本>-linux-x86_64/coglink-edge /opt/coglink-edge/coglink-edge
sudo chmod +x /opt/coglink-edge/coglink-edge
sudo systemctl start coglink-edge
```

**关键**：`/etc/coglink/edge.yaml` 保持不动 —— 令牌不在新二进制里，不需要重新填。

## 构建期的安全约束（解释为什么「包里没有令牌」）

- 构建脚本要求 `tokens.edge_token` 必须是占位符，否则**拒绝构建**（`tools/build.py`）
- 发布前还有一道门禁：扫描 ZIP 成员，一旦命中 `edge_enroll-<32hex>`、`admin-<32hex>`、`client_token` 就**拒绝上传**，日志只列脱敏文件名
- 内嵌配置从不写进 ZIP（只用于调试导出）

所以：**任何 edge 包里都不该出现真实令牌**。如果你下载的包里 grep 到了，立刻告诉我，并按泄漏处理。

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动失败，提示占位符未替换 | 用的还是包内内嵌配置 | 把完整 `edge.yaml` 放到二进制同目录，或 `--config` 指过去 |
| 启动失败，提示配置无效 | YAML 缩进错、令牌带了引号外空格 | 用 `python -c "import yaml,sys;yaml.safe_load(open('/etc/coglink/edge.yaml'))"` 验一遍 |
| 还是用旧令牌连上 | 配置优先级被更高层覆盖 | 检查 systemd `ExecStart` 的 `--config` 与 `COGLINK_CONFIG` |
| 换上后 center 显示两台设备 | 连 `device.json` 也一起换了 | 恢复原 `device.json`，只换配置 |
| 构建报 `CENTER_INFO_PUBLIC_B64 missing` | 环境缺 secret | 按 B1 生成并写入 |
| 构建报 `tokens 必须只包含 client_id` | 清单里带了令牌 | 重新生成无令牌清单 |
