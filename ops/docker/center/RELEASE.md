# CogLink Center @VERSION@ (@ARCH@)

自包含部署包：镜像 tar + compose + center.yaml.example。

- 架构：`@ARCH@`
- 首次部署：从 `center.yaml.example` 复制 `data/center.yaml`，填写 `tokens.edge_enroll`、`tokens.admin` 和 `admin.password`，再执行 `./install.sh --check` 与 `./install.sh`。如果 `data/center.yaml` 尚不存在，安装器会先复制模板。安装器补齐缺失的 `data/secret_key` 并保留已有密钥。Center 启动时同步凭据，客户端通过平台签发的激活码登记。
- 升级：保留 `data/`，旧版根目录 `center.yaml` 复制到 `data/center.yaml`，只替换镜像与 compose。
- 容器内所有运行态数据都在 `/data`（数据库、blob、日志、secret_key），宿主机挂载 `./data` 和只读的 `./data/center.yaml`。
- `center.yaml.example` 默认 `server.host: 0.0.0.0`；`public_url` 需改成设备可访问地址。

站点 HTTPS 由 Nginx 终结。用于连接站点的公开 CA 由站点 PKI 提供。
