# Center 1.3.3 升级与测试记录（2026-11-23）

| 项 | 值 |
|---|---|
| 宿主 | `corerain` 本机，Docker 29.9.3 |
| 原版本 | `coglink-center:1.3.2`（容器 `coglink-center`，Up 12h healthy） |
| 新版本 | `coglink-center:1.3.3` |
| 部署方式 | `tools/deploy_center.sh 1.3.3` |
| 数据 | 从 `1.3.2` 迁移 `center.yaml` + `data/`；备份 `~/software/coglink-py-server/1.3.2.bak-20261123` |
| 结果 | **healthy** |

---

## 一、构建与部署

1. 在宿主机用 `ops/docker/Dockerfile` 构建镜像：

   ```bash
   docker build -f ops/docker/Dockerfile \
     --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
     -t coglink-center:1.3.3 .
   ```

   镜像内 `coglink.__version__ = 1.3.3`。

2. 产出自包含部署包 `dist/1.3.3/center-deploy/CogLink-Center-1.3.3.zip`
   （镜像 tar + compose + install/uninstall + center.yaml.example + manifest + SHA256SUMS）。

3. 执行升级：

   ```bash
   bash tools/deploy_center.sh 1.3.3
   ```

   脚本依次完成：解压 → 校验 SHA → 停旧 compose → `docker load` → `up -d` → 健康检查。
   旧数据/配置从最近带 `data/secret_key` 的版本目录迁移，**未覆盖运行态**。

## 二、测试

| 项 | 命令/接口 | 结果 |
|---|---|---|
| 容器 | `docker ps` | `coglink-center:1.3.3`，`Up (healthy)`，`0.0.0.0:8080->8080/tcp` |
| 版本 | `docker exec coglink-center python -c "import coglink; print(coglink.__version__)"` | `1.3.3` |
| 登录页 | `GET http://127.0.0.1:8080/admin/login` | `200` |
| 管理身份 | `GET /api/v1/admin/me`（现有 admin token） | `200`，`role=admin` |
| 客户端同步 | `sync_status`（1.3.3 client 编译包，节点 `01M828PM3KBXXFP7WXS2C0VMPQ`） | `is_error=false`，`center_latest=V1.0` |
| 中心状态 | `GET /api/v1/kb/releases/current` / `nodes/{node}/status`（client token） | 均 `200` |
| 日志 | `docker logs coglink-center` | 正常启动、WebSocket 接受连接，无报错 |
| 管理初始化 | 部署脚本第 6 步 | 已有管理员，跳过（数据保留） |

## 三、回滚

```bash
# 1) 停 1.3.3
docker compose -f ~/software/coglink-py-server/1.3.3/compose.yaml down
# 2) 用备份目录的 compose 起 1.3.2
docker compose -f ~/software/coglink-py-server/1.3.2.bak-20261123/compose.yaml up -d
```

备份目录包含升级前的 `center.yaml`、`data/`、镜像 tar 与 compose；
升级后未删除 1.3.2 部署目录（`deploy_center.sh` 只停不删）。

## 三之五、Docker 安装修复（2026-11-23 应用）

按 `coglink-center-1.3.3-dockerfix` 补丁更新安装脚本与配置模板，amd64/arm64 共用：

- `ops/docker/center/install.sh`：
  - 模板路径统一 `/data/*`（`/etc/coglink/secret_key`、`/var/lib/coglink`、`/var/log/coglink` 不再出现）；
  - 首次安装自动生成 `tokens.client`（`client-<32 hex>`），重复执行保留；
  - 同时支持 `docker compose` 与 `docker-compose`，拒绝 v1；
  - 按 `uname -m` 选择 `<...>-amd64.tar` / `<...>-arm64.tar`；
  - 端口从 compose 解析并用 `docker inspect` 校正；等待超时打印日志并 `exit 1`；
  - `center.yaml` 生成/改写后 `chmod 600`。
- `ops/docker/center/center.yaml.example`：路径全 `/data/*`，`tokens.client` 仅注释占位（空串会导致启动校验失败）。
- 模板自检：`bash ops/docker/center/verify.sh`（全部通过）。

**实测（amd64，临时目录/端口 28090）**：

| 检查 | 结果 |
|---|---|
| 首次安装 | 自动生成 `center.yaml`、`data/secret_key`、`tokens.client`；`/admin/login=200` |
| 管理员 | `admin` 创建成功 |
| 重复执行 | `center.yaml` / `secret_key` md5 与 mtime 不变；`RestartCount=0`、`StartedAt` 不变 |
| 容器 | healthy |
| compose 兼容 | 用假的 `docker`（compose 子命令失败）+ 可用的 `docker-compose` 包装器测试：`uninstall.sh` 与 `install.sh --check` 均走 standalone 路径成功 |

## 四、注意

- 本次升级保留原 `center.yaml` 与 `data/`，管理员账号、知识库、设备身份均未重置。
- `deploy_center.sh` 会从最新含 `data/secret_key` 的目录迁移；未来升级前不要随意删旧版本目录。
- 客户端 1.3.3 编译包已绑定 1.3.3 发布节点；`sync_status` 已验证。
- center 镜像未推送到远程 registry，当前只在本机 Docker。
