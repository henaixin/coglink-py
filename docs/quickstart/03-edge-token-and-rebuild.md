# 03 · edge 安装、换令牌与升级

一句话结论：**edge 二进制里没有任何令牌**。令牌写在程序目录的 `edge.yaml`，
改完执行 `start-edge.sh` 即可，**不需要重新构建**；只有「连版本一起升级」才换包。

## 包内有什么

Linux（`CogLink-Edge-2.1.0-linux-x86_64.zip`）：

```
CogLink-Edge-2.1.0-linux-x86_64/
├── coglink-edge
├── edge.yaml            # 完整配置模板，tokens.edge_token 是占位符
├── start-edge.sh        # 校验令牌 → 后台拉起 edge → 自己立即退出
├── manifest.json
└── SHA256SUMS
```

Windows（`CogLink-Edge-2.1.0-windows-x86_64.zip`）：

```
CogLink-Edge-2.1.0-windows-x86_64/
├── coglink-edge.exe
├── coglink-edge-console.exe
├── edge.yaml
├── start-edge.cmd
├── putty/               # plink.exe / pscp.exe / puttygen.exe / LICENSE.txt
├── manifest.json
└── SHA256SUMS
```

## 先搞清楚 edge 从哪里读配置

按优先级从高到低，第一个命中的生效：

1. 命令行 `--config <路径>`
2. 环境变量 `COGLINK_CONFIG`
3. **程序目录的 `edge.yaml`**

2.1.0 起 edge **不再内嵌** `edge.yaml`，也不从 `/etc/coglink`、`/var/lib` 读默认值。
**改完不生效，就是被 `--config` 或 `COGLINK_CONFIG` 盖住了。**

## 令牌从哪来

edge 没有「激活码」，也不需要去管理页点「新建登记码」。令牌就是 center 的
`center.yaml` 里那一行：

```yaml
tokens:
  edge_enroll: "edge_enroll-<32 位小写十六进制>"
```

center 启动时把它同步进登记表。装 edge 时把这个值**原样**填进 edge 的
`edge.yaml` 的 `tokens.edge_token`。

> 这个值由部署人在 `center.yaml` 里定，**所有 edge 共用同一个注册令牌**；
> 换值就等于全部 edge 一起换。edge 没有单独的激活码。

## 第 1 步：下载并解压

```bash
mkdir -p ~/Downloads/coglink-edge
cd ~/Downloads/coglink-edge
gh release download edge-linux-v2.1.0 --repo henaixin/coglink-py \
  --pattern "CogLink-Edge-2.1.0-linux-x86_64.zip" \
  --pattern "SHA256SUMS" \
  --pattern "BUILD-REPORT.md"
sha256sum -c --ignore-missing SHA256SUMS
unzip -q CogLink-Edge-2.1.0-linux-x86_64.zip
cd CogLink-Edge-2.1.0-linux-x86_64
```

## 第 2 步：填令牌

```bash
chmod +x start-edge.sh
chmod 600 edge.yaml
vi edge.yaml
```

只改这一行（其余段保持模板完整）：

```yaml
tokens:
  edge_token: "edge_enroll-<把 center.yaml 里的值原样粘过来>"
```

`edge.yaml` 权限必须是 `0600`：

```bash
chmod 600 edge.yaml
```

## 第 3 步：启动

```bash
./start-edge.sh
```

脚本行为是固定的：

- `edge_token` 还是占位符 `__EDGE_ENROLL_TOKEN__` → **报错退出**，提示补全，不猜也不生成
- 令牌合法 → 后台拉起 edge，**脚本自己立即退出**（不会常驻）

预期：命令马上回到 shell。确认进程与产物：

```bash
pgrep -af coglink-edge
ls state/ logs/
```

登记成功后 `state/device.json` 出现（设备身份，**升级时要保留**）。
日志里应看到连上 center、设备登记成功的记录，没有 token 相关错误。

排障时可以前台跑（会占用当前终端）：

```bash
./coglink-edge --config ./edge.yaml
```

Windows：编辑 `edge.yaml` 后执行

```cmd
start-edge.cmd
```

命令立即返回，用 `tasklist | findstr coglink-edge` 确认进程在。

## 第 4 步：在 center 上确认

管理页 → 设备列表 → 该设备**在线**，且「最后上线时间」是刚刚。

> 同一个 `state/device.json` 还在，所以**不需要重新注册**、
> 也不会在 center 上多出一台重复设备。换的是「凭据」，不是「身份」。

## 换令牌（不重建、不换包）

1. 在 center 的 `center.yaml` 里改 `tokens.edge_enroll`，重启容器：

   ```bash
   cd /home/corerain/naixin/coglink-center-2.1.0
   NEW_TOKEN="edge_enroll-$(openssl rand -hex 16)"
   sed -i "s|^  edge_enroll:.*|  edge_enroll: \"$NEW_TOKEN\"|" center.yaml
   install -m 600 /dev/null ~/edge-token.txt
   printf '%s\n' "$NEW_TOKEN" > ~/edge-token.txt
   docker compose -f compose.yaml restart center
   ```

   新值在 `~/edge-token.txt`（`0600`），下一步粘到 edge，用完删掉。

2. 把新值填进 edge 的 `edge.yaml`，重启 edge：

   ```bash
   cd ~/Downloads/coglink-edge/CogLink-Edge-2.1.0-linux-x86_64
   pkill -f '/CogLink-Edge-2.1.0-linux-x86_64/coglink-edge'
   ./start-edge.sh
   ```

3. `pgrep -af coglink-edge` 有进程，管理页设备在线即完成。

**不要动 `state/`**：里面是设备身份，换了会在 center 上多出一台新设备。

## center 升级后，edge 要不要动？

**不用。** 令牌不在发布包里，升级 center 不会让 edge 失效；只要
`tokens.edge_enroll` 没变，edge 照旧连。

只有两件事需要动 edge：

1. **换了令牌** → 按上一节改 `edge.yaml` 并重启 edge。
2. **要换 edge 自身的版本** → 把新包解压到新目录，把旧目录的 `edge.yaml`
   与 `state/` 原样复制过去，停旧进程、在新目录执行 `start-edge.sh`。
   令牌和 `state/device.json` 都不变，所以**不用重新填令牌、也不会多出设备**。

> 换版本时 `edge.yaml` 与 `state/` 必须保留。真正会变的只有 `coglink-edge`
> 可执行文件和 `start-edge.sh`。

## 验证包里确实没有令牌

```bash
strings CogLink-Edge-2.1.0-linux-x86_64/coglink-edge | grep -c "edge_enroll-"
strings CogLink-Edge-2.1.0-linux-x86_64/coglink-edge | grep -c "__EDGE_ENROLL_TOKEN__"
```

两条都应当是 `0`。如果下载的包里 grep 到了真令牌，立刻停下来按泄漏处理并上报。

没有 `strings` 时用：

```bash
grep -a -c "edge_enroll-" CogLink-Edge-2.1.0-linux-x86_64/coglink-edge
```

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `start-edge.sh` 报「请补全 edge 注册令牌」 | 还是占位符 | 把 `tokens.edge_token` 改成真实值 |
| 启动失败，提示配置无效 | YAML 缩进错、值带了多余空格 | 用 `python3 -c "import yaml;yaml.safe_load(open('edge.yaml'))"` 验一遍 |
| 启动后立刻退出 | 上一次进程还在占用端口 | `pgrep -af coglink-edge` 看是否已有实例 |
| 还是用旧令牌连上 | `--config` / `COGLINK_CONFIG` 指到别处 | 检查启动参数与环境变量 |
| 换上后 center 显示两台设备 | 连 `state/` 也一起换了 | 恢复原 `state/device.json`，只换配置 |
| 数据写到了程序目录外 | 启动参数或配置里指了别的 state/logs 路径 | 去掉覆盖项，让默认落在程序目录 |
