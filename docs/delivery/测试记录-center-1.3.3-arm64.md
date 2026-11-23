# Center 1.3.3 ARM64 构建与测试记录（2026-11-23）

| 项 | 值 |
|---|---|
| 目标架构 | `linux/arm64`（aarch64） |
| 镜像 | `coglink-center:1.3.3-arm64` |
| 构建方式 | 宿主机 Docker buildx + QEMU（`tonistiigi/binfmt --install arm64`） |
| 部署包 | `dist/1.3.3-arm64/center-deploy/CogLink-Center-1.3.3-arm64.zip` |
| 验证宿主 | x86_64 + QEMU（`linux/arm64` 模拟） |
| 结果 | 镜像可启动；`coglink.__version__=1.3.3`；`/admin/login` 200 |

## 构建

```bash
# 1) 在 x86_64 宿主注册 arm64 binfmt（只需一次）
docker run --privileged --rm tonistiigi/binfmt --install arm64

# 2) 构建 arm64 镜像
docker buildx build --platform linux/arm64 --load \
  -f ops/docker/Dockerfile \
  --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
  -t coglink-center:1.3.3-arm64 .
```

- 镜像架构确认：`docker image inspect ... --format '{{.Architecture}}'` → `arm64`；
- 容器内 `coglink.__version__` → `1.3.3`；
- 依赖层实际拉取的是 `*aarch64.whl`（uvloop/watchfiles/cffi/cryptography 等），不是 amd64 轮子。

## QEMU 启动验证

用临时配置/数据在 `18080` 端口启动 ARM 容器：

```bash
mkdir -p /tmp/coglink-arm-test/data
cp center.yaml.example /tmp/coglink-arm-test/center.yaml
# 必须把 server.host 改成 0.0.0.0；compose 直接暴露 8080
head -c 32 /dev/urandom > /tmp/coglink-arm-test/data/secret_key

docker run -d --name coglink-center-arm-test --platform linux/arm64 \
  -p 18080:8080 \
  -v /tmp/coglink-arm-test/center.yaml:/etc/coglink/center.yaml:ro \
  -v /tmp/coglink-arm-test/data:/data \
  -v /tmp/coglink-arm-test/data/secret_key:/etc/coglink/secret_key:ro \
  coglink-center:1.3.3-arm64
```

结果：

| 检查 | 结果 |
|---|---|
| 容器启动 | `Up`（QEMU 下启动约 25–30 秒） |
| `GET /admin/login` | **200** |
| `docker exec ... python -c "import coglink; print(...)"` | **1.3.3** |
| 应用日志 | `Uvicorn running on http://0.0.0.0:8080`，无 traceback |

> QEMU 下较慢，健康检查会先 `starting` 一段时间；真实 ARM 设备上应快得多。
> 测试容器与临时目录已删除。

## 交付包

`CogLink-Center-1.3.3-arm64.zip` 内含：

- `images/coglink-center-1.3.3-arm64.tar`
- `compose.yaml`（`platform: linux/arm64`，端口 8080）
- `install.sh` / `uninstall.sh`
- `center.yaml.example`（`server.host: 0.0.0.0`，`public_url` 需按现场改）
- `manifest.json`（`platforms: ["linux/arm64"]`）+ `SHA256SUMS`

## 安装脚本（与 amd64 共用）

ARM 包内的 `install.sh` 与 `center.yaml.example` 来自 `ops/docker/center/`，与 amd64 完全同源：

- 路径统一 `/data/*`；自动补 `tokens.client`；兼容 compose v2；按 `uname -m` 选择 arm64 镜像；
- 端口解析、超时失败、`chmod 600` 均已包含；
- amd64 上已用同一脚本完成首次安装/幂等/健康验证（见 `测试记录-center-1.3.3.md` §三之五）；
- ARM 侧本次验证到镜像启动与 `/admin/login=200`；`install.sh` 的 arch 选择逻辑在 ARM 宿主上走 `aarch64 → arm64`。

## 现场部署

```bash
unzip CogLink-Center-1.3.3-arm64.zip
cd center-deploy
# 可选：先改 center.yaml.example 的 public_url
./install.sh
```

升级时保留旧 `center.yaml` 与 `data/`，只替换镜像/compose；
`data/secret_key` 必须延续，否则已有会话/签名失效。

## 注意

- 本包只包含 **center**；client/edge 是编译包，需在目标平台各自编译。
- 若设备是 32 位 `armv7`，本 arm64 镜像不能运行，需要单独用 armv7 基础镜像构建（当前未产出）。
- ARM 镜像未推送远程 registry，只在本机 Docker 与部署包 tar 中。
