# 01 · center 部署（一步步照做）

center 是管理平台，所有令牌都由它签发。装完之后你才需要 client 和 edge。

## 你需要先准备好

- 一台 Linux 服务器（`x86_64` 或 `aarch64`），2 核 4 GB 起，磁盘 20 GB 起
- 已装 Docker 20.10+，且 **compose 是 v2**（`docker compose version` 能输出版本号）
  - 如果只输出了 `docker-compose` 且版本是 `v1.x`，先升级：本包要求 v2
- 服务器 8080 端口可访问（或被反向代理转发）
- **不需要联网**：镜像、依赖、配置模板都在包里

## 第 1 步：下载并解压

在 Releases 页找到 `center-v<版本>`，下载与你机器架构对应的那个包：

```bash
# x86_64 机器
unzip CogLink-Center-<版本>-linux-amd64.zip
cd CogLink-Center-<版本>-linux-amd64
```

```bash
# ARM64 机器
unzip CogLink-Center-<版本>-linux-arm64.zip
cd CogLink-Center-<版本>-linux-arm64
```

包里应当有：`install.sh`、`uninstall.sh`、`compose.yaml`、`center.yaml.example`、`gen-center-info.sh`、`images/`、`manifest.json`、`SHA256SUMS`。

## 第 2 步：校验完整性

```bash
sha256sum -c SHA256SUMS
```

预期：每一行都以 `OK` 结尾，且没有 `FAILED`。出现 `FAILED` 就重新下载，**不要继续**。

## 第 3 步：预检（不启动任何东西）

```bash
bash install.sh --check
```

预期：输出 `✓ center.yaml 校验通过`（未生成实例配置时校验的是模板），进程退出码 0。
这一步会先 `docker load` 镜像，所以第一次会稍慢。

## 第 4 步：正式安装

```bash
bash install.sh
```

它会依次做 6 件事，日志里能看到 `step 1/6` … `step 6/6`：

1. 检查 Docker 与 compose v2
2. 校验发布包（`SHA256SUMS` 覆盖镜像包、`manifest.json`、`compose.yaml`、`center.yaml.example`）
3. 判断本机架构，挑对应的镜像包
4. 载入镜像
5. 从 `center.yaml.example` 生成实例配置 `center.yaml`（权限 `0600`）
6. 启动容器并等待 `/admin/login` 就绪（默认最多等 90 秒，可用 `WAIT_SECONDS` 调整）

预期最后一行类似：`✓ center 已就绪：https://<主机>:8080/admin/login`

> 端口被占用时改端口重跑：
> ```bash
> COGLINK_CENTER_HOST_PORT=8081 bash install.sh
> ```

## 第 5 步：登录并立刻改密码

浏览器打开 `https://<主机>:8080/admin/login`。

- 默认账号：`admin`
- 默认密码：`coglink`（来自包内模板 `admin.password`）

**登录后第一件事就是改密码**：管理页 → 账号安全 → 修改密码。

想让密码从安装起就不是默认值：在第 4 步之前编辑包根目录的 `center.yaml.example`，
把 `admin.password` 改成你自己的（至少 8 位），再执行 `bash install.sh`。

## 第 6 步：签发 edge 注册码（给装机的人用）

管理页 → **登记码 → 新建**。

- 得到的字符串形如 `edge_enroll-` + 32 位小写十六进制
- **只显示一次**，立刻复制保存（后面装 edge 要用）
- 给每个站点、每台机器单独签发一个，方便单独吊销

## 常用运维命令

```bash
cd <包目录>
bash install.sh --check                     # 只校验配置，不启停服务
docker compose -f compose.yaml ps           # 看容器状态
docker compose -f compose.yaml logs -f center   # 看实时日志
docker compose -f compose.yaml restart center    # 重启
bash uninstall.sh                           # 卸载（数据目录默认保留）
```

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `未找到 compose v2` / `docker-compose 是 v1` | compose 版本太旧 | 装 docker compose v2 插件，或升级 docker-compose 到 v2 |
| `SHA256SUMS 未覆盖 …` / `SHA256SUMS 校验失败` | 包不完整或下载损坏 | 重新下载，别手工改包内文件 |
| `manifest.json platform 与本机架构不一致` | 下错架构的包 | 换 `linux-amd64` / `linux-arm64` |
| 等待 `/admin/login` 超时 | 端口没放开、反代没配、内存不足 | 先看日志：`docker compose -f compose.yaml logs --tail 100 center` |
| 登录页能开但登录失败 | 密码被改过 | 看 `center.yaml` 的 `admin.username`；忘记密码需按运维流程重置 |
| 容器起不来，日志提示缺 `secret_key_file` | 会话密钥文件缺失 | 按模板注释先创建 `secret_key`（`0600`）再启动 |

## 安全底线

- `center.yaml` 权限必须是 `0600`；任何 `tokens.*` 内容都不要贴进聊天、工单、日志
- `install.sh` 与 `--check` 都不会打印任何令牌
- 需要把 center 信息交给构建流水线时，用 `gen-center-info.sh` 生成**无令牌**清单（只含 `center_id`、`server.*`、`tls.ca_pem`、`tokens.client_id`）
