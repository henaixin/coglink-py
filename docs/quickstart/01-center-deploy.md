# 01 · center 部署（一步步照做）

center 是管理平台，所有令牌都由它签发。装完之后你才需要 client 和 edge。

本文以 **site-b（`42.4.50.11`，ARM64）** 为例；命令里的架构字面量换成
`linux-amd64` 就是 x86_64 机器。

## 你需要先准备好

- 一台 Linux 服务器（`aarch64` 或 `x86_64`），2 核 4 GB 起，磁盘 20 GB 起
- 已装 Docker 20.10+，且 **compose 是 v2**（`docker compose version` 能输出版本号）
  - 如果只输出了 `docker-compose` 且版本是 `v1.x`，先升级：本包要求 v2
- 宿主机 `18080` 端口可回源（site-b 前面有 nginx 监听 `8083`）
- 站点 CA 已放在 `~/coglink-secrets/site-b-center-ca.crt`
- **不需要联网**：镜像、依赖、配置模板都在包里

## 第 1 步：下载并解压

在 Releases 页找到 `center-v2.1.0`，下载全部资产（至少要有对应架构的 zip、
`SHA256SUMS`、`BUILD-REPORT.md`）：

```bash
mkdir -p /home/corerain/naixin
cd /home/corerain/naixin
gh release download center-v2.1.0 --repo henaixin/coglink-py
```

```bash
sha256sum -c SHA256SUMS
```

预期：每一行都以 `OK` 结尾，且没有 `FAILED`。出现 `FAILED` 就重新下载，
**不要继续**。

```bash
unzip -q CogLink-Center-2.1.0-linux-arm64.zip
mv CogLink-Center-2.1.0-linux-arm64 /home/corerain/naixin/coglink-center-2.1.0
cd /home/corerain/naixin/coglink-center-2.1.0
```

包里应当有：

```
compose.yaml
install.sh
uninstall.sh
center.yaml.example
data/
images/certs/coglink-center-ca.crt
images/certs/center-info.yaml（站点正式包）
images/coglink-center-2.1.0-linux-arm64.tar
manifest.json
SHA256SUMS
```

> ZIP 含空的 `data/`。`data/center.yaml` 由 `install.sh` 从 `center.yaml.example` 生成。
> 站点包安装完成后，`data/center-info.yaml` 保存已校验的构建期模板。

**`center.yaml.example` 受 `SHA256SUMS` 校验，不要改它**（改了 `sha256sum -c` 会失败）。
要改的是实例 `data/center.yaml`。

## 第 2 步：预检（不启动任何东西）

```bash
bash install.sh --check
```

预期：输出 `Center 配置校验通过`，进程退出码 0（未生成实例配置时校验的是模板）。
这一步会先 `docker load` 镜像，所以第一次会稍慢；它不会启动容器。

## 第 3 步：生成实例配置并填令牌

```bash
mkdir -p data
(umask 077; cp center.yaml.example data/center.yaml)
chmod 600 data/center.yaml
```

用编辑器打开 `data/center.yaml`，按下面三类改（键名以包内模板为准）：

```yaml
server:
  public_url: "https://42.4.50.11:8083"

tokens:
  edge_enroll: "edge_enroll-<32 位小写十六进制>"   # 部署人自己生成，边端要用同一个值
  admin: "admin-<32 位小写十六进制>"                # 管理面 API 令牌

admin:
  username: "admin"
  password: '<your-admin-password>' # 至少 8 位，不要用 coglink
```

生成两个令牌（不要手敲）：

```bash
EDGE_ENROLL="edge_enroll-$(openssl rand -hex 16)"
ADMIN_TOKEN="admin-$(openssl rand -hex 16)"
sed -i "s|^  edge_enroll:.*|  edge_enroll: \"$EDGE_ENROLL\"|" data/center.yaml
sed -i "s|^  admin:.*|  admin: \"$ADMIN_TOKEN\"|" data/center.yaml
sed -i "s|^  password:.*|  password: '<your-admin-password>'|" data/center.yaml
sed -i 's|^  public_url:.*|  public_url: "https://42.4.50.11:8083"|' data/center.yaml
```

部署前请在 `data/center.yaml` 中用自设初始口令替换 `<your-admin-password>`。首次登录后必须按第 6 步修改初始口令。

> `tokens.edge_enroll` 就是 edge 的注册令牌。**edge 没有「激活码」**，
> 将该值设为构建环境的 `EDGE_ENROLL`，再重新出包（见 03 篇）。
> 这三个值不要提交到仓库，也不要贴群聊。

## 第 4 步：正式安装

```bash
COGLINK_CENTER_HOST_PORT=18080 bash install.sh
```

它会依次做 6 件事，日志里能看到 `step 1/6` … `step 6/6`：

1. 检查 Docker 与 compose v2
2. 校验发布包（`SHA256SUMS` 覆盖镜像包、`manifest.json`、`compose.yaml`、`center.yaml.example`）
3. 判断本机架构、载入镜像、准备配置与 `data/`
4. 准备会话签名密钥 `data/secret_key`（已存在则复用，**不要删**，删了所有登录会话失效）
5. 启动容器并等待 `/admin/login` 就绪（默认最多等 90 秒，可用 `WAIT_SECONDS` 调整）
6. 从 `images/certs/` 安装构建期站点模板到 `data/center-info.yaml`

预期最后一行类似：`✓ center 已就绪：http://127.0.0.1:18080/admin/login`。

端口被占用时改端口重跑：

```bash
COGLINK_CENTER_HOST_PORT=18081 bash install.sh
```

## 第 5 步：确认 nginx 的 8083 入口

site-b 的 nginx 已经在 `8083` 上做 TLS 反代到 `127.0.0.1:18080`，重装 center
**不需要改 nginx**。只做验证：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://42.4.50.11:8083/admin/login
```

预期：`200`。如果返回不是 200，先查回源：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18080/admin/login
```

新机器要从零配 nginx 时，按
[`docs/refactor/08-部署与升级.md`](../refactor/08-部署与升级.md) §TLS 反向代理
填写证书路径，`proxy_pass` 指到 `http://127.0.0.1:18080`，然后 `nginx -t` 并重载。

## 第 6 步：登录

浏览器打开 `https://42.4.50.11:8083/admin/login`，接受自签证书（先核对指纹）。

- 账号：`admin`
- 密码：第 3 步写进 `data/center.yaml` 的 `admin.password`

**登录后第一件事就是改密码**：管理页 → 账号安全 → 修改密码。
改完密码记得同步更新 `data/center.yaml` 的 `admin.password`，否则下次重装/迁移会对不上。

## 第 7 步：确认 center-info 与 edge 令牌

安装完成后，`data/center-info.yaml` 是给构建流水线用的站点元数据：

```bash
sed -n '1,25p' data/center-info.yaml
```

2.1.0 起它是**占位符模板**：

- `tokens.edge_enroll`、`tokens.admin_token` 是占位符，不是真令牌
- `tokens.admin_passwd: coglink`
- `version` 与包版本一致，`tls.ca_pem` 是站点 CA

实例真令牌保存在 `data/center.yaml`（`0600`）。Edge 构建从发布环境取得登记令牌并编入单文件。
**不要把 `data/center.yaml` 的内容复制进 `center-info` 或发布包。**

## 常用运维命令

```bash
cd /home/corerain/naixin/coglink-center-2.1.0
bash install.sh --check                          # 只校验配置，不启停服务
docker compose -f compose.yaml ps                # 看容器状态
docker compose -f compose.yaml logs -f center    # 看实时日志
docker compose -f compose.yaml restart center    # 改完 data/center.yaml 后重启
bash uninstall.sh                                # 卸载（data/ 默认保留）
```

在线备份（三库 + 配置，输出到 `data/backups/`）：

```bash
docker exec coglink-center python -m coglink.center backup /data/backups/manual
```

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `未找到 compose v2` / `docker-compose 是 v1` | compose 版本太旧 | 装 docker compose v2 插件，或升级 docker-compose 到 v2 |
| `SHA256SUMS 未覆盖 …` / `SHA256SUMS 校验失败` | 包不完整、下载损坏，或改了模板 `center.yaml.example` | 重新下载；只改实例 `data/center.yaml` |
| `manifest.json platform 与本机架构不一致` | 下错架构的包 | 换 `linux-amd64` / `linux-arm64` |
| 等待 `/admin/login` 超时 | 端口没放开、反代没配、内存不足 | 先看日志：`docker compose -f compose.yaml logs --tail 100 center` |
| 登录页能开但登录失败 | 密码与 `data/center.yaml` 不一致 | 核对 `admin.username` / `admin.password`；忘记密码按运维流程重置 |
| 容器起不来，日志提示缺 `secret_key_file` | `data/secret_key` 缺失或为空 | 确认 `data/` 挂载正确；不要手工删该文件 |
| 浏览器提示证书不受信任 | 自签证书 | 核对 CA 指纹后接受，不要关闭校验 |

## 安全底线

- `data/center.yaml`、`data/secret_key` 权限必须是 `0600`
- 任何 `tokens.*` 内容都不要贴进聊天、工单、日志
- `install.sh` 与 `--check` 都不会打印任何令牌
- 发布包里只有占位符；如果你在包里 grep 到真令牌，立刻按泄漏处理并上报
