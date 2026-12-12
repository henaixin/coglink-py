# 傻瓜教程：从零装好 CogLink 三端

> 本目录只讲**怎么一步步敲命令**。设计理由、参数含义、验收判据在
> [`docs/refactor/08-部署与升级.md`](../refactor/08-部署与升级.md) 与
> [`docs/deployment/交付与部署手册.md`](../deployment/交付与部署手册.md)，这里不重复。

## 三条路线，按你要做的事选

| 你要做的事 | 打开哪一篇 | 大概耗时 |
|---|---|---|
| 在一台机器上装 center（管理平台） | [01-center-deploy.md](01-center-deploy.md) | 10 分钟 |
| 给某台电脑装 client（连上 center 干活） | [02-client-install.md](02-client-install.md) | 5 分钟 |
| center 上生成的 edge 注册码换了，要更新 edge | [03-edge-token-and-rebuild.md](03-edge-token-and-rebuild.md) | 3 分钟（不必重新构建） |

## 三个一次讲清的常识

1. **令牌只由 center 签发，绝不写进仓库。**
   发布出来的安装包里**没有任何令牌**，都只有占位符；真实令牌在安装时写进配置文件。
   看到 `edge_enroll-<32 位小写十六进制>` 这种，就是占位符（真实令牌长得一样，但只在 center 上出现一次），必须替换。

2. **配置文件优先级（edge / client 都一样，从高到低）：**
   `--config 参数` → 环境变量（`COGLINK_CONFIG`） → 程序同目录的 `edge.yaml` / `client.yaml` → 包内内嵌配置。
   改了 yaml 却不生效，**九成是上面某一层把它盖住了**。

3. **配置文件权限必须 `0600`**（`chmod 600`），里面是令牌。

## 版本与产物在哪

产物在 GitHub Releases：`client-v<版本>`、`edge-linux-v<版本>`、`edge-windows-v<版本>`、`center-v<版本>`。
每个 release 都带 `SHA256SUMS` 和 `BUILD-REPORT.md`；**先校验再解压**，校验命令在各篇第一步。
