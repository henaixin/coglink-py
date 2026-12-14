# 01 · center 部署（一步步照做）

center 是管理平台，所有令牌都由它签发。装完之后你才需要 client 和 edge。

本文以 **site-b（`42.4.50.11`，ARM64）** 为例；命令里的架构字面量换成
`linux-amd64` 就是 x86_64 机器。

## 你需要先准备好

- 一台 Linux 服务器（`aarch64` 或 `x86_64`），2 核 4 GB 起，磁盘 20 GB 起
- 已装 Docker 20.10+ 和 Compose，支持 `docker compose` 及独立的 `docker-compose` v1/v2
- 宿主机 `18080` 端口可回源（site-b 前面有 nginx 监听 `8083`）
- **不需要联网**：镜像、依赖、配置模板都在包里

## 第 1 步：下载并解压

在 Releases 页选择包含新版安装器的 `center-v<版本>`，下载该 Release 的全部资产。将命令中的 `VERSION` 换成所选版本。

```bash
mkdir -p /home/corerain/naixin
cd /home/corerain/naixin
VERSION="<版本>"
gh release download "center-v${VERSION}" --repo henaixin/coglink-py
```

```bash
sha256sum -c SHA256SUMS
```

预期：每一行都以 `OK` 结尾，且没有 `FAILED`。出现 `FAILED` 就重新下载，
**不要继续**。

```bash
unzip -q "CogLink-Center-${VERSION}-linux-arm64.zip"
mv "CogLink-Center-${VERSION}-linux-arm64" "/home/corerain/naixin/coglink-center-${VERSION}"
cd "/home/corerain/naixin/coglink-center-${VERSION}"
```

包里应当有：

```
compose.yaml
install.sh
uninstall.sh
center.yaml.example
data/
images/coglink-center-<版本>-linux-arm64.tar
manifest.json
SHA256SUMS
```

> ZIP 含空的 `data/`。`data/center.yaml` 由 `install.sh` 从 `center.yaml.example` 生成。

保留包内模板，用实例 `data/center.yaml` 保存站点设置。

## 第 2 步：预检（不启动服务）

```bash
bash install.sh --check
```

安装器先校验并载入镜像，再在临时容器中运行 `check-config`。全新包的示例令牌和默认密码会被拒绝。完成第 3 步后重跑，预期输出 `Center 配置校验通过`，退出码 0。缺少 `data/secret_key` 时还会提示正式安装会生成。

## 第 3 步：生成实例配置并填令牌

```bash
mkdir -p data
(umask 077; cp center.yaml.example data/center.yaml)
chmod 600 data/center.yaml
```

用编辑器打开 `data/center.yaml`，将 `https://center.example.invalid` 换成设备和客户端可访问的实际 HTTPS 地址，否则登记和连接会使用占位域名。以下示例域名与端口需要按现场替换。

```yaml
server:
  public_url: "https://center.example.org:8083"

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
sed -i 's|^  public_url:.*|  public_url: "https://center.example.org:8083"|' data/center.yaml
```

部署前请在 `data/center.yaml` 中用自设初始口令替换 `<your-admin-password>`。首次登录后必须按第 6 步修改初始口令。

> `tokens.edge_enroll` 就是 edge 的注册令牌。**edge 没有「激活码」**，
> 将该值设为构建环境的 `EDGE_ENROLL`，再重新出包（见 03 篇）。
> 这三个值不要提交到仓库，也不要贴群聊。

## 第 4 步：正式安装

启动服务前按[部署手册 §6.1](../deployment/交付与部署手册.md#61-包与解压布局)准备实例会话密钥。

```bash
COGLINK_CENTER_HOST_PORT=18080 bash install.sh
```

安装依次检测 Docker 和 Compose、校验所选镜像、准备配置并载入镜像、补齐缺失的会话签名密钥、启动服务。已有的 `data/secret_key` 会保留。日志会显示 `http://127.0.0.1:18080/admin/login -> 200` 与 `安装完成`。等待默认 90 秒，可用 `WAIT_SECONDS` 调整。

端口被占用时改端口重跑：

```bash
COGLINK_CENTER_HOST_PORT=18081 bash install.sh
```

## 第 5 步：确认 nginx 的 8083 入口

以下示例使用 `8083` 对外提供 HTTPS，反代到 `127.0.0.1:18080`。替换为现场入口后执行验证。

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://center.example.org:8083/admin/login
```

预期：`200`。如果返回不是 200，先查回源：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18080/admin/login
```

新机器要从零配 nginx 时，按
[`docs/refactor/08-部署与升级.md`](../refactor/08-部署与升级.md) §TLS 反向代理
填写证书路径，`proxy_pass` 指到 `http://127.0.0.1:18080`，然后 `nginx -t` 并重载。

## 第 6 步：登录

浏览器打开 `https://center.example.org:8083/admin/login`，接受自签证书（先核对指纹）。

- 账号：`admin`
- 密码：第 3 步写进 `data/center.yaml` 的 `admin.password`

**登录后第一件事就是改密码**：管理页 → 账号安全 → 修改密码。
改完密码记得同步更新 `data/center.yaml` 的 `admin.password`，否则下次重装/迁移会对不上。

## 第 7 步：确认公开 CA 与 Edge 登记令牌

站点 HTTPS 由 Nginx 终结，公开 CA 由站点 PKI 提供给浏览器和下游组件。Edge 构建从发布环境取得登记令牌并编入单文件。实例真令牌保存在 `data/center.yaml`（`0600`）。

## 常用运维命令

```bash
cd "/home/corerain/naixin/coglink-center-${VERSION}"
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
| `未找到可用的 docker compose 或 docker-compose` | 缺少 Compose 命令 | 安装 Compose 插件或独立的 docker-compose |
| `SHA256SUMS 校验失败` | 所选镜像条目缺失、重复或校验和不符 | 重新下载并校验发布资产 |
| `manifest.json platform 与本机架构不一致` | 下错架构的包 | 换 `linux-amd64` / `linux-arm64` |
| 等待 `/admin/login` 超时 | 端口没放开、反代没配、内存不足 | 先看日志：`docker compose -f compose.yaml logs --tail 100 center` |
| 登录页能开但登录失败 | 密码与 `data/center.yaml` 不一致 | 核对 `admin.username` / `admin.password`；忘记密码按运维流程重置 |
| 容器起不来，日志提示缺 `secret_key_file` | `data/secret_key` 缺失或为空 | 新装缺密钥时重跑 `./install.sh`。旧部署从备份恢复原文件并确认 `data/` 挂载正确 |
| 浏览器提示证书不受信任 | 自签证书 | 核对 CA 指纹后接受，不要关闭校验 |

## 安全底线

- `data/center.yaml`、`data/secret_key` 权限必须是 `0600`
- 任何 `tokens.*` 内容都不要贴进聊天、工单、日志
- `install.sh` 与 `--check` 都不会打印任何令牌
- 发布包里只有占位符；如果你在包里 grep 到真令牌，立刻按泄漏处理并上报
