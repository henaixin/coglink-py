# CogLink Center @VERSION@ (linux/arm64)

自包含 ARM64 部署包：`images/coglink-center-@VERSION@-arm64.tar` + compose + center.yaml.example。

- 架构：`linux/arm64`（aarch64）
- 首次部署：`./install.sh`，生成 `center.yaml`、`data/secret_key`，并尝试创建管理员。
- 升级：保留旧 `center.yaml` 与 `data/`，只替换镜像与 compose。
- `center.yaml.example` 默认 `server.host: 0.0.0.0`；`public_url` 需改成设备可访问地址。
