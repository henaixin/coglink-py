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
| 把已有 center 升级到 2.1.0 | [06-center-upgrade.md](06-center-upgrade.md) | 10 分钟 |
| 把已有 client 换到新 center / 新 CA | [07-client-upgrade.md](07-client-upgrade.md) | 5 分钟 |

## 当前站点只有一个：site-b

| 项 | 值 |
|---|---|
| 主机名 | `42.4.50.11` |
| 对外入口 | `https://42.4.50.11:8083`（nginx，自签 TLS） |
| center 宿主机端口 | `18080` |
| center 容器内端口 | `8080` |
| center 当前目录（2.0.0） | `/home/corerain/naixin/coglink-center-2.0.0/` |
| center 2.1.0 目标目录 | `/home/corerain/naixin/coglink-center-2.1.0/` |
| 站点 CA | `~/coglink-secrets/site-b-center-ca.crt` |
| CA SHA-256 指纹 | `7B:58:DA:ED:DB:50:8A:1D:6C:D4:AB:C1:0D:27:16:59:42:28:78:D0:B0:A2:8C:FE:A7:36:CB:19:A0:C6:B2:CE` |

浏览器第一次打开 `8083` 会提示「证书不受信任」——这是自签证书的正常现象。
点开证书详情，确认上面的指纹一致后再继续；不一致就停下来查原因，不要点「继续访问」。

## 三件必须先知道的事

1. **令牌在部署时注入，不在构建时写死。**
   - center：令牌在实例 `center.yaml` 里，权限 `0600`。
   - edge：**二进制不含任何令牌**；包内 `edge.yaml` 的 `tokens.edge_token` 是占位符
     `__EDGE_ENROLL_TOKEN__`，人补全后执行 `start-edge.sh`。
   - client：安装包里没有真令牌，用**一次性登记码**在装完后执行 `coglink-client init`
     生成 `client_id` 与 token。
   - `center-info` 是给构建流水线用的**占位符模板**（`tokens.edge_enroll` /
     `tokens.admin_token` 是占位符，`admin_passwd: coglink`），不要把真令牌写进包里。

2. **配置优先级（从高到低，第一个命中的生效）：**
   - edge：`--config <路径>` → 环境变量 `COGLINK_CONFIG` → 程序目录的 `edge.yaml`。
     2.1.0 起 edge **不再内嵌** `edge.yaml`。
   - client：`--config <路径>` → 环境变量 `COGLINK_CONFIG` → 包内 `config/client.yaml`
     → `~/.config/coglink/client.yaml`。
   - center：容器固定读 `/etc/coglink/center.yaml`，由 `compose.yaml` 把实例
     `center.yaml` 只读挂进去。改完 `center.yaml` 要重启容器才生效（进程在启动时读）。

   改了 yaml 却不生效，**九成是上面某一层把它盖住了**。

3. **含令牌的文件权限必须 `0600`：** `center.yaml`、`edge.yaml`、`client.yaml`、
   `data/secret_key`。这些内容不要贴进聊天、工单、日志。

## 版本与产物在哪

产物在 GitHub Releases：`client-v<版本>`、`edge-linux-v<版本>`、`edge-windows-v<版本>`、
`center-v<版本>`。2.1.0 对应 `client-v2.1.0`、`edge-linux-v2.1.0`、
`edge-windows-v2.1.0`、`center-v2.1.0`。

每个 release 都带 `SHA256SUMS` 和 `BUILD-REPORT.md`；**先校验再解压**，
校验命令在各篇第一步。
