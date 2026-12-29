# 傻瓜教程：从零装好 CogLink 三端

> 本目录只讲**怎么一步步敲命令**。设计理由、参数含义、验收判据在
> [`docs/refactor/08-部署与升级.md`](../refactor/08-部署与升级.md) 与
> [`docs/deployment/交付与部署手册.md`](../deployment/交付与部署手册.md)，这里不重复。

## 按你要做的事选一篇

| 你要做的事 | 打开哪一篇 | 大概耗时 |
|---|---|---|
| 在一台 Linux 机器上装 center（管理平台） | [01-center-deploy.md](01-center-deploy.md) | 10 分钟 |
| 给某台电脑装 client（连上 center 干活） | [02-client-install.md](02-client-install.md) | 5 分钟 |
| 给现场机器装 edge / 换 edge 令牌 | [03-edge-token-and-rebuild.md](03-edge-token-and-rebuild.md) | 5 分钟 |
| 把已有 center 升级到 2.3.0 | [06-center-upgrade.md](06-center-upgrade.md) | 10 分钟 |
| 把已有 client 换到新 center / 新 CA | [07-client-upgrade.md](07-client-upgrade.md) | 5 分钟 |

## 当前站点只有一个：site-b

| 项 | 值 |
|---|---|
| 主机名 | `42.4.50.11` |
| 对外入口 | `https://42.4.50.11:8083`（nginx，自签 TLS） |
| center 宿主机端口 | `18080` |
| center 容器内端口 | `8080` |
| center 当前目录（2.0.0） | `/home/corerain/naixin/coglink-center-2.0.0/` |
| center 2.3.0 目标目录 | `/home/corerain/naixin/coglink-center-2.3.0/` |
| 站点 CA | `~/coglink-secrets/site-b-center-ca.crt` |
| CA SHA-256 指纹 | `B2:4A:DE:B2:37:87:FF:28:11:96:34:58:3A:75:12:55:B3:AD:58:43:2D:B0:16:BC:D3:05:20:6D:E9:3F:3F:75` |

浏览器第一次打开 `8083` 会提示「证书不受信任」——这是自签证书的正常现象。
点开证书详情，确认上面的指纹一致后再继续；不一致就停下来查原因，不要点「继续访问」。

**指纹从哪来。** 上表的值取自 GitHub Environment `site-b` 的 `CA_CRT`，不是从浏览器证书页抄来的。
需要复核或换站点时，用 `validate_template_only=true` 派发一次 `release-center.yml`（`arch` 任选，
不用填 `public_url`），日志里的 `Release CA SHA-256: <64 位十六进制>` 就是权威值。
文档里的指纹必须与它逐字符一致（比较时忽略冒号与大小写）。

## 三件必须先知道的事

1. **各组件的凭据来源。**
   - center：令牌在实例 `center.yaml` 里，权限 `0600`。
   - edge：Actions 构建时读取 `EDGE_ENROLL`，将完整站点配置以 Base64 编入可执行文件。
   - client：安装包里没有真令牌，用**一次性登记码**在装完后执行 `coglink-client init`
     生成 `client_id` 与 token。
   - `center-info` 是给构建流水线用的**占位符模板**（`tokens.edge_enroll` /
     `tokens.admin_token` 是占位符，`admin_passwd: coglink`），不要把真令牌写进包里。

2. **配置优先级（从高到低，第一个命中的生效）：**
   - edge：`--config <路径>` → `COGLINK_EDGE_CONFIG` → 构建期内嵌配置。
     放在程序目录的 `edge.yaml` 不会被自动读取。
   - client：`--config <路径>` → 环境变量 `COGLINK_CONFIG` → 包内 `config/client.yaml`
     → `~/.config/coglink/client.yaml`。
   - center：容器固定读 `/etc/coglink/center.yaml`，由 `compose.yaml` 把实例
     `center.yaml` 只读挂进去。改完 `center.yaml` 要重启容器才生效（进程在启动时读）。

   改了 yaml 却不生效，**九成是上面某一层把它盖住了**。

3. **含令牌的文件权限必须 `0600`：** `center.yaml`、`client.yaml`、
   `data/secret_key`。这些内容不要贴进聊天、工单、日志。

## 版本与产物在哪

在 GitHub Releases 按站点查找 `client-v<版本>-<环境名>`、`edge-linux-v<版本>-<环境名>`、
`edge-windows-v<版本>-<环境名>` 和 `center-v<版本>-admin-<中心 ID>-<环境名>`。Center 基础包使用
`center-v<版本>`。历史 2.3.0 包对应 `client-v2.3.0`、`edge-linux-v2.3.0`、
`edge-windows-v2.3.0`、`center-v2.3.0`。

每个 release 都带 `SHA256SUMS` 和 `BUILD-REPORT.md`；**先校验再解压**，
校验命令在各篇第一步。
