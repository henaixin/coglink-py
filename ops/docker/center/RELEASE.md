# CogLink Center @VERSION@ (@ARCH@)

自包含部署包：镜像 tar + compose + center.yaml.example。

- 架构：`@ARCH@`
- 首次部署：`./install.sh`，自动生成 `center.yaml`、`data/secret_key`，设置 edge 登记令牌并创建管理员。客户端通过平台签发的激活码获得令牌。
- 升级：保留旧 `center.yaml` 与 `data/`，只替换镜像与 compose。
- 容器内所有运行态数据都在 `/data`（数据库、blob、日志、secret_key），宿主机只挂 `./data`。
- `center.yaml.example` 默认 `server.host: 0.0.0.0`；`public_url` 需改成设备可访问地址。
