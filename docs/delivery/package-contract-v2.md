# CogLink 交付包契约 v2

> 状态：已批准，v2 发布流程的实施依据。
> 范围：`release.yaml` v2、构建/导出脚本、交付包内容与校验。
> 基线：`master` 的 `1239b94`；v1 流水线保留并改读 `release-v1.yaml`。
> 原则：**Center 是基线；client MCP、client skill、admin、edge 都由具体 center 的
> `center-info.yaml` 导出。** 除生成后的 per-center 产物外，仓库与公共包不得含真实令牌。

## 目录

- [1. 目标与非目标](#1-目标与非目标)
- [2. 组件与产物矩阵](#2-组件与产物矩阵)
- [3. 包目录树](#3-包目录树)
- [4. center-info.yaml](#4-center-infoyaml)
- [5. 配置 schema](#5-配置-schema)
- [6. Center 导出流程](#6-center-导出流程)
- [7. 版本、manifest 与校验和](#7-版本manifest-与校验和)
- [8. 安全规则](#8-安全规则)
- [9. 升级与轮换语义](#9-升级与轮换语义)
- [10. 验证矩阵](#10-验证矩阵)
- [11. 从 v1 四包布局迁移](#11-从-v1-四包布局迁移)
- [12. 平台矩阵](#12-平台矩阵)
- [13. 待决问题](#13-待决问题)

## 1. 目标与非目标

### 目标

| # | 目标 |
|---|---|
| G1 | Center 按 CPU 架构独立出包；目标机只需 Docker 与包内镜像 tar，断网可部署。 |
| G2 | Edge 的 URL、公开 CA 和登记占位符在构建期嵌入，首次登记读取现场独立配置。 |
| G3 | client 拆成 MCP 包与 Skill 包，各自可独立交付、升级。 |
| G4 | admin 只交付一个中心管理 Skill 包，不冒充 MCP，不携带独立安装器。 |
| G5 | 下游包以站点 `center-info.yaml` 绑定 `center_id`，所需凭据独立提供。 |
| G6 | 包内容可静态校验：文件白名单、权限、SHA-256、manifest/schema 一致。 |

### 非目标

| # | 非目标 |
|---|---|
| N1 | 不在本契约内改动业务代码、配置模型或数据库 schema。 |
| N2 | 不承诺多架构镜像合一的 center 包。 |
| N3 | Edge ZIP 不附带外部配置；现场维护独立的登记配置。 |
| N4 | 不把 client Skill 与 MCP 二进制重新合并。 |
| N5 | 不为 admin 提供 MCP server、独立 `install.sh` 或顶层 `connect/`、`openapi/`、`prompts/` 目录。 |
| N6 | 不定义签名体系；v2 只要求 SHA-256 完整性校验。 |

## 2. 组件与产物矩阵

| 产物 | `component` | 平台 | 是否 per-center | 含秘密 | 压缩格式 |
|---|---|---|---|---|---|
| `CogLink-Center-<version>-linux-amd64.zip` | `center` | `linux-amd64` | 否 | 否 | zip |
| `CogLink-Center-<version>-linux-arm64.zip` | `center` | `linux-arm64` | 否 | 否 | zip |
| `CogLink-Edge-<version>-linux-x86_64.zip` | `edge` | `linux-x86_64` | 是 | 否，内嵌登记占位符 | zip |
| `CogLink-Edge-<version>-linux-arm64.zip` | `edge` | `linux-arm64` | 是 | 否，内嵌登记占位符 | zip |
| `CogLink-Edge-<version>-windows-x86_64.zip` | `edge` | `windows-x86_64` | 是 | 否，内嵌登记占位符 | zip |
| `CogLink-Edge-<version>-windows-x86_64-console.zip` | `edge` | `windows-x86_64` | 是 | 否，内嵌登记占位符 | zip |
| `CogLink-Client-MCP-<version>-linux-x86_64.zip` | `client-mcp` | `linux-x86_64` | 是 | 否，登记模板 | zip |
| `CogLink-Client-MCP-<version>-windows-x86_64.zip` | `client-mcp` | `windows-x86_64` | 是 | 否，登记模板 | zip |
| `CogLink-Client-Skill-<version>.zip` | `client-skill` | `any` | 是（带 `center_id`） | 否 | zip |
| `CogLink-Admin-<version>.zip` | `admin` | `any` | 是 | 是，`admin.yaml` | zip |

命名规则：

- `<version>` 取自 `release.yaml` 的对应组件，与 manifest 和适用的二进制 `--version` 一致。`pyproject.toml` 的发行版本跟随 center。
- 解压后的顶层目录名等于压缩包去掉扩展名，例如
  `CogLink-Edge-<version>-linux-x86_64/`；Windows 对应
  `CogLink-Edge-<version>-windows-x86_64/`（GUI）或
  `CogLink-Edge-<version>-windows-x86_64-console/`。
- Center 的架构段只能用 `linux-amd64`、`linux-arm64`；一个包只含一个架构的镜像。
- client MCP 与 edge 的架构段使用 `linux-x86_64` 或 `windows-x86_64`；两种平台包均属
  v2 范围，同一版本按平台分别出包。client Skill 与 admin 无架构段。
- 本文中的 `x86` 一律指 `x86_64`（64 位）；32 位 x86（`i386` / `i686`）不在 v2 范围，
  不提供对应产物。
- 不允许同一版本同时发布“多架构 center 包”和“分架构 center 包”。

## 3. 包目录树

以下文件集是**精确白名单**；未列出的顶层文件默认禁止。`manifest.json` 与
`SHA256SUMS` 是所有包的必有文件。

### 3.1 Center（每架构一包）

```text
CogLink-Center-<version>-linux-<arch>/
├── center.yaml.example
├── compose.yaml
├── data/ (空目录)
├── images/
│   ├── coglink-center-<version>-linux-<arch>.tar
│   └── certs/
│       ├── coglink-center-ca.crt
│       └── center-info.yaml (站点正式包)
├── install.sh
├── manifest.json
├── SHA256SUMS
└── uninstall.sh
```

解压和安装后的顶层均为上述 8 项。ZIP 含空的 `data/`，安装后实例配置和端口覆盖文件写入该目录。

约束：

- `install.sh` 载入包内镜像并启动 Compose。安装过程不需要拉取镜像。
- 站点正式包的 `images/certs/center-info.yaml` 由 Actions 从 `CONFIG` 和 `CA_CRT` 生成。安装器验证文件校验和与实例 HTTPS 地址，成功后将模板复制到 `data/center-info.yaml`。通用包可省略站点模板。通用包升级会校验已有清单，发现不一致时保留原文件并提示处理。
- `compose.yaml` 必须使用 `image:`，不得包含 `build:`，也不得引用包外源码。
- 包内不得出现 `Dockerfile`、`src/`、`migrations/`、`pyproject.toml`、`uv.lock` 或任何构建上下文。
- `uninstall.sh` 默认只停服务；清理数据必须显式传 `--purge`，且 `data/` 与
  `data/secret_key` 的备份提示必须保留。
- arm64 包与 amd64 包目录树完全相同，仅镜像 tar 名、镜像架构和 `manifest.platform` 不同。

### 3.2 Edge

```text
CogLink-Edge-<version>-linux-x86_64/
└── coglink-edge

CogLink-Edge-<version>-windows-x86_64/
└── coglink-edge.exe

CogLink-Edge-<version>-windows-x86_64-console/
└── coglink-edge-console.exe
```

- 每个 ZIP 恰好一个 `0755` 可执行文件。ARM64 使用 `linux-arm64`。校验和与构建报告在 Release 级别发布。
- Windows GUI 与 console 分开打包，每个可执行文件内置 `plink.exe`、`pscp.exe`、`puttygen.exe` 和 `LICENSE.txt`。
- 完整 Edge 配置在构建时用站点元数据和有效的 `EDGE_ENROLL` 生成，经 Base64 编入 PyInstaller onefile。
- Windows `.exe` 在 Windows runner 或主机上用 PyInstaller 构建。

### 3.3 Client MCP

```text
CogLink-Client-MCP-<version>-linux-x86_64/
├── bin/
│   └── coglink-client
├── config/
│   └── client.yaml
├── certs/
│   └── coglink-center-ca.crt
├── manifest.json
└── SHA256SUMS
```

```text
CogLink-Client-MCP-<version>-windows-x86_64/
├── bin/
│   └── coglink-client.exe
├── config/
│   └── client.yaml
├── certs/
│   └── coglink-center-ca.crt
├── manifest.json
└── SHA256SUMS
```

约束：

- Linux 包内 `coglink-client` 权限 `0755`；Windows 包内 `bin/coglink-client.exe` 的
  manifest `mode` 记为 `0755`；两种包的 `client.yaml` 权限 `0600`，CA 权限 `0644`。
- MCP 只读 `config/client.yaml`。包内不得出现 `.json`/`.toml` 形式的 MCP 配置、
  `mcpServers` 模板、环境变量配置或第二份 `client.yaml`。
- 不得包含 Skill、`skills/`、安装器、源码或额外的令牌文件；Windows client MCP 包
  同样不得包含 skills。
- Client MCP 导出包均为待登记模板。`client.id`、`client.name` 与
  `knowledge.node_id` 固定为 `__enroll__`，`credentials.token_store` 为 `inline`、
  `credentials.token` 为空。不得出现固定 `client_id` 或 `client_token`。
- 终端运行 `coglink-client init --enrollment-code-file code.txt`，从
  `POST /api/v1/client/enroll` 兑换一次性身份；成功后写回 `client.yaml`（`0600`）
  并删除 code 文件。每台终端使用独立 code，不得复制已初始化的配置。
- Windows `coglink-client.exe` 必须在 Windows runner/主机上用 PyInstaller 构建；不得
  用 Linux 交叉编译或伪造 Windows 产物。

### 3.4 Client Skill

```text
CogLink-Client-Skill-<version>/
├── skills/
│   ├── coglink/
│   ├── ask/
│   ├── crip/
│   ├── remote/
│   ├── sync-data/
│   └── _shared/
├── manifest.json
└── SHA256SUMS
```

约束：

- 只含 Skill 文档与 `_shared/` 共用文档；目录内容以 `ops/packaging/skills/` 为准。
- 不得含二进制、`client.yaml`、CA、MCP 配置或安装脚本。

### 3.5 Admin

```text
CogLink-Admin-<version>/
├── admin.yaml
├── skills/
│   └── coglink-admin/
│       ├── SKILL.md
│       ├── references/          # 可选，仅限 skill 目录内
│       └── scripts/             # 可选，仅限 skill 目录内
├── manifest.json
└── SHA256SUMS
```

约束：

- `admin.yaml` 位于包根，权限 `0600`；skill 文档按 `../../admin.yaml` 引用它。
- 不得有 MCP 二进制、`mcp/`、`mcpServers`、独立 `install.sh`。
- 不得有顶层 `connect/`、`openapi/`、`prompts/`；必要的参考文档或辅助脚本只能放进
  `skills/coglink-admin/` 内。

## 4. center-info.yaml

`center-info.yaml` 是 per-center 导出的站点元数据，包含 Center 身份、地址、公开 CA 和客户端标识。

| 项 | 规定 |
|---|---|
| 位置 | center 部署目录 `data/center-info.yaml`，或导出时显式传入的路径 |
| 权限 | `0600`；父目录不得为全局可写 |
| 生命周期 | 正式 Center 包从构建期模板安装；备份与 `data/` 一起做 |
| 分发 | Center ZIP 仅含构建期占位符模板；运行态站点文件留在部署目录 |
| 身份 | `center_id` 在 center 生命周期内稳定；恢复备份不得改变 |

正式 Center 包在构建时从 `CONFIG` 和 `CA_CRT` 生成 `images/certs/center-info.yaml`。安装器复制经校验的模板。
站点模板只含已批准的元数据和令牌占位符。`server.public_url` 必须为 `https://`。
维护者应在同一站点的 `CONFIG` 中保留原 `center_id`，以便升级与恢复使用同一身份。
以下示例描述下游工具仍支持的历史站点清单格式。

```yaml
schema: "coglink.center-info/v1"
center_id: "<26 位 ULID>"
version: "<center 版本>"
api_version: "v1"
generated_at: "<RFC 3339 时间>"

server:
  public_url: "https://<center-host>:<port>"
  client_ws_url: "wss://<center-host>:<port>/ws/v1/client"
  edge_ws_url: "wss://<center-host>:<port>/ws/v1/edge"
  api_url: "https://<center-host>:<port>/api/v1"
  edge_enroll_url: "https://<center-host>:<port>/api/v1/edge/enroll"

tls:
  verify: true
  ca_pem: |
    -----BEGIN CERTIFICATE-----
    <CA PEM>
    -----END CERTIFICATE-----

# 可选：client 与 client-skill 导出不需要任何令牌字段，整块可省略
tokens:
  client_id: "<client_id>"
```

字段规则：

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema` | 是 | 固定 `coglink.center-info/v1` |
| `center_id` | 是 | ULID；写进所有导出包的 manifest |
| `version` | 是 | 已部署 center 的版本；下游导出用 `--center-version` 校验 |
| `api_version` | 是 | 固定 `v1` |
| `server.*` | 是 | 均为绝对 URL；client/edge 的 WS 与 enroll 路径必须与 center 一致 |
| `tls.ca_pem` | 是 | 完整 PEM；必须与 center 实际服务的证书链和包内 CA 一致 |
| `tokens.client_id` | 否 | 旧版兼容字段；v2 已不再由它推导 `client.yaml.client.id` 或 `knowledge.node_id` |
| `tokens` | 按导出类型 | client 与 client-skill 可整块省略；Admin 与 Edge 的输入要求见 §6.2 |

`CENTER_INFO_PUBLIC_B64` 保存元数据的 Base64 形式。Admin 独立工作流用 `ADMIN_TOKEN` 生成
受限的令牌文件，详细切换顺序见 [CI/CD 交付手册](../deployment/CI-CD-交付手册.md#5-阶段-c按站点导出下游包)。

## 5. 配置 schema

### 5.1 client.yaml

`client.yaml` 由 center-info 渲染，导出后允许现场编辑。`version: 1` 沿用现有
`ClientConfig`；v2 新增 `center.ca_pem`，并要求包内使用 `token_store: inline`。

```yaml
version: 1
client:
  id: "__enroll__"
  name: "__enroll__"
center:
  ws_url: "<center-info.server.client_ws_url>"
  api_url: "<center-info.server.api_url>"
  tls_verify: true
  ca_pem: |
    -----BEGIN CERTIFICATE-----
    <CA PEM>
    -----END CERTIFICATE-----
  connect_timeout_ms: 10000
  reconnect_min_ms: 1000
  reconnect_max_ms: 60000
credentials:
  token_store: inline
  token: ""
knowledge:
  node_id: "__enroll__"
  workspace: "~/.local/state/coglink/workspace"
  state_dir: "~/.local/state/coglink"
  ignore_file: ".coglinkignore"
  version_check_timeout_ms: 5000
  download_timeout_ms: 60000
  max_bundle_mb: 200
  max_file_mb: 5
tasks:
  heartbeat_interval_ms: 30000
  deadline_ms: 1800000
  stale_ttl_ms: 65000
serial:
  allow: []
  max_read_bytes: 65536
logging:
  level: "info"
  file: "~/.local/state/coglink/logs/client.log"
```

不变量：`knowledge.node_id == client.id`；未知字段必须拒绝（`extra=forbid`）；
真实 `client.yaml` 权限 `0600` 且不得提交。

构建期 `client.id`、`client.name` 与 `knowledge.node_id` 一律为 `__enroll__` 占位符，
`credentials.token` 为空字符串；`--client-name` 仅为兼容旧脚本而保留，不再影响包内容。
终端执行 `coglink-client init --enrollment-code-file <code>` 用一次性登记码换回真实的
`node_id` + `token`，两者同时写回 `client.yaml`（`0600`）并删除登记码文件。

### 5.2 admin.yaml

admin 不使用 MCP，只读这一份配置。`api_base` 不含 `/api/v1`，`api_version` 单独给。

```yaml
version: 1
center:
  api_base: "<center-info.server.public_url>"
  api_version: "v1"
  tls_verify: true
  ca_pem: |
    -----BEGIN CERTIFICATE-----
    <CA PEM>
    -----END CERTIFICATE-----
credentials:
  admin_token: "<由 --admin-token-file 读取>"
```

不变量：`admin_token` 是 `Authorization: Bearer` 管理凭据，不得与 `client_token`
或 edge enroll token 混用；`admin.yaml` 权限 `0600`。

### 5.3 Edge 内嵌配置

Edge 的站点配置在构建期嵌入二进制，内嵌令牌字段使用全零占位符。包内不得有配置副本。

```yaml
version: 1
agent:
  name: "<导出参数 --edge-name>"
  state_dir: "/var/lib/coglink-edge"
center:
  ws_url: "<center-info.server.edge_ws_url>"
  enroll_url: "<center-info.server.edge_enroll_url>"
  tls_verify: true
  ca_pem: |
    -----BEGIN CERTIFICATE-----
    <CA PEM>
    -----END CERTIFICATE-----
  reconnect_min_ms: 1000
  reconnect_max_ms: 60000
  register_timeout_seconds: 60
tokens:
  edge_token: "<全零登记占位符>"
runtime:
  fast_lane: 8
  slow_lane: 2
  queue_size: 32
  max_output_bytes: 1048576
  heartbeat_interval_ms: 30000
  default_deadline_ms: 1800000
serial:
  allow:
    - "/dev/ttyUSB*"
    - "/dev/ttyACM*"
  max_read_bytes: 65536
upgrade:
  enabled: true
  releases_dir: "/opt/coglink-edge/releases"
  current_link: "/opt/coglink-edge/current"
  previous_link: "/opt/coglink-edge/previous"
  self_check_seconds: 60
logging:
  level: "info"
  dir: "/var/log/coglink-edge"
```

首次登记使用程序内嵌的站点地址、CA 和令牌。配置在启动时解码至内存。站点或令牌变更时更新
Actions Environment，再重新构建和导出 Edge。

### 5.4 CA 的落点

| 消费方 | CA 形态 |
|---|---|
| center 包 | `images/certs/coglink-center-ca.crt` |
| client MCP | `client.yaml` 的 `center.ca_pem` + 包内 `certs/coglink-center-ca.crt` |
| admin | `admin.yaml` 的 `center.ca_pem` |
| edge | 二进制内嵌配置的 `center.ca_pem`；无外部 CA 文件 |

所有 `ca_pem` 必须与 center-info 的 `tls.ca_pem` 逐字节一致。

## 6. Center 导出流程

### 6.1 前置条件

1. center 已按对应架构包部署并通过 `/admin/login` 健康检查。
2. `data/center-info.yaml` 已生成，权限 `0600`，Client MCP 只需站点连接元数据，`tokens` 可省略。
3. 导出环境持有 v2 release 模板与目标平台构建工具链；若导出机不是 center 主机，
   `center-info.yaml` 必须以受控方式传输，不得进入工单、聊天或普通日志。

### 6.2 导出器契约

Client 使用 `tools/export_client_mcp_v2.py --require-token-free`，
client-skill 使用 `tools/export_skills_v2.py --step client-skill --require-token-free`。
Admin 使用同一技能导出器的 `--step admin --admin-token-file <path>`。
Client 与 Admin 导出器通过 `--center-info <path>` 获取站点元数据，`--center-version` 为已部署版本。

Edge 正式工作流默认读取 GitHub Environment `site-b` 的 `CONFIG`、`CA_CRT` 和 `EDGE_ENROLL`。
前两项生成临时站点元数据。`tools/build.py` 用该元数据和进程环境中的 `EDGE_ENROLL` 构建 onefile，
`tools/export_edge_v2.py` 校验并打包已编译的文件。下面是 Linux x86_64 的对应命令。
`CENTER_INFO` 指向站点模板，`CENTER_VERSION` 是已部署 Center 版本，`EDGE_VERSION` 取自
`release.yaml`，`CENTER_ID` 是目标站点 ID。运行前在构建进程环境中设置 `EDGE_ENROLL`。

```bash
uv run --frozen --extra edge python tools/build.py --v2 --only edge \
  --edge-center-info "$CENTER_INFO" --edge-center-version "$CENTER_VERSION"
uv run --frozen --no-sync python tools/export_edge_v2.py --platform linux-x86_64 \
  --version "$EDGE_VERSION" --center-id "$CENTER_ID" --binary dist/coglink-edge --out packages
uv run --frozen --no-sync python tools/verify_v2_packages.py --edge-single-file \
  --entry edge-linux --packages packages --expect-center-id "$CENTER_ID"
```

Linux ARM64 构建时将 `--extra edge` 替换为构建参数 `--no-gui`（放在 `--only edge` 之后），
导出平台和校验条目分别使用 `linux-arm64` 和 `edge-linux-arm64`。
Windows 使用 [Windows 构建入口](../../ops/windows/BUILD-WINDOWS.md)，添加 `-EdgeOnly` 可只构建 Edge GUI 和 console 两个 ZIP。

`--require-token-free` 的作用范围：client 与 client-skill 导出允许 center-info 的
`tokens` 整块省略，或仅保留旧版 `client_id`；CI（`.github/workflows/client.yml`）里
client-skill 步骤复用同一份 `CENTER_INFO_PUBLIC_B64`，即使未传 `--ca-sha256`、
未重新生成站点模板，也必须能导出成功。显式提供的 `tokens` 必须是映射。
Admin 使用 `--admin-token-file` 时，`tokens` 必须只包含非空的 `client_id`，令牌由文件提供。
未传该参数时，Admin 从 `tokens.admin_token` 读取。Edge 的无令牌导出需要占位符模板或 `client_id`。

导出步骤：

| # | 动作 | 结果 |
|---|---|---|
| 1 | 校验 center-info schema、版本、URL、`center_id`；Admin 单独校验令牌文件 | 不合格直接失败 |
| 2 | 渲染 `client.yaml`、`admin.yaml`、edge 内嵌配置 | 使用站点地址和 CA；Admin 使用独立管理令牌，Edge 构建使用 `EDGE_ENROLL` |
| 3 | 复制 client Skill 源文件 | `client-skill` 包，无秘密 |
| 4 | 用 client MCP 二进制模板 + 渲染后的 `client.yaml` 装配；按目标平台选择 `coglink-client` 或 `coglink-client.exe` | `client-mcp` 包 |
| 5 | 用 admin Skill 模板 + 渲染后的 `admin.yaml` 装配 | `admin` 包 |
| 6 | 用渲染后的 edge 配置重新构建 onefile；Linux 在 Linux 主机、Windows 在 Windows 主机分别构建 | `edge` 包，单可执行文件 |
| 7 | 按平台/组件命名。Edge 的校验和放在 Release 层，其余组件写包内 `manifest.json` 与 `SHA256SUMS` | 可交付 |

硬性规则：

- 导出器不得改写预编译 edge 二进制内的字符串来“注入”令牌；必须重新构建。
- 导出器不得把 `center-info.yaml`、`client.yaml`、`admin.yaml` 或 edge 配置放进
  `client-skill` 包或任何公共模板。
- 同一站点的包必须绑定相同的 `center_id`。Edge 校验二进制内嵌的站点 ID，其余绑定站点的包校验 `manifest.center_id`。
- 每次导出都从 center-info 重新渲染，不复用上一次导出的 `client.yaml`/`admin.yaml`。
- PyInstaller 不跨平台：Windows client MCP 与 edge 必须在 Windows runner/主机构建，
  不得用 Linux 交叉编译或伪造 `.exe`。

## 7. 版本、manifest 与校验和

### 7.1 版本规则

| 字段 | 规则 |
|---|---|
| `version` | 包所属组件的三段版本。`release.yaml` 的顶层值等于 center 版本，admin 和 client-skill 跟随 client |
| `api_version` | 协议与管理 API 版本，当前固定 `v1` |
| `center_id` | per-center 导出包的绑定身份；center 基础包为 `null` |
| `component` | `center` / `edge` / `client-mcp` / `client-skill` / `admin` |
| `platform` | `linux-amd64` / `linux-arm64` / `linux-x86_64` / `windows-x86_64` / `any` |

### 7.2 manifest.json

本节适用于含 manifest 的组件及历史包。CORE-76 Edge 单文件包的版本、平台和站点 ID 由校验器读取
可执行文件内嵌数据。`manifest.json` 的 `files` 覆盖除 manifest 与 `SHA256SUMS` 以外的所有文件。

```json
{
  "schema": "coglink.package/v2",
  "component": "client-mcp",
  "version": "<version>",
  "center_id": "<center_id 或 null>",
  "api_version": "v1",
  "platform": "linux-x86_64",
  "built_at": "<RFC 3339>",
  "commit": "<git commit>",
  "reproducible": false,
  "secrets": {
    "embedded": false,
    "rotation": "enrollment"
  },
  "files": [
    {
      "path": "bin/coglink-client",
      "size": 12345678,
      "sha256": "<64 位小写 hex>",
      "mode": "0755"
    }
  ]
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema` | 是 | 固定 `coglink.package/v2` |
| `component` | 是 | 第 7.1 节的枚举 |
| `version` | 是 | 发布版本 |
| `center_id` | 是 | center 基础包写 `null`；其余写非空 ULID |
| `api_version` | 是 | 当前固定 `v1` |
| `platform` | 是 | 第 7.1 节的枚举 |
| `built_at` | 是 | RFC 3339 |
| `commit` | 是 | 构建源 commit；无法取得时写 `"unknown"` |
| `reproducible` | 是 | PyInstaller 产物固定 `false`，不得伪装可复现 |
| `secrets.embedded` | 是 | client-mcp、edge 占位符包、center/client-skill 为 `false`；admin 与内嵌真实令牌的 edge 包为 `true` |
| `secrets.rotation` | 是 | client-mcp 为 `enrollment`；admin 和 edge 占位符包为 `edit-yaml`；内嵌真实令牌的 edge 包为 `rebuild`；center/client-skill 为 `none` |
| `files[]` | 是 | 每项含 `path`、`size`、`sha256`、`mode` |

Windows client MCP 与 edge 的 `platform` 固定为 `windows-x86_64`；`files[].path`
使用实际文件名（`bin/coglink-client.exe`、`coglink-edge.exe` 或 `coglink-edge-console.exe`）。Windows 包内
`.exe` 的 `mode` 记为 `0755`，解压到 Windows 后不使用 POSIX 权限位。

### 7.3 SHA256SUMS

- CORE-76 Edge 在 Release 层发布 `SHA256SUMS`。其余组件在包根提供 `SHA256SUMS`。
- 格式固定为 `<64 位小写 sha256>  <包内相对路径>`，两空格分隔。
- 覆盖除 `SHA256SUMS` 自身以外的全部文件，包含 `manifest.json`。
- 安装/解压后先执行 `sha256sum -c SHA256SUMS`，任一不符即停止。
- SHA-256 只证明内容未损坏；不能替代传输渠道保护或身份认证。

## 8. 安全规则

| # | 规则 |
|---|---|
| S1 | 仓库只允许占位令牌；`center-info.yaml`、真实 `client.yaml`、`admin.yaml`、edge 构建配置、`credentials.txt` 一律不提交。 |
| S2 | 公共/通用包（center、client-skill）不得含真实令牌或 `center_id` 之外的秘密。 |
| S3 | per-center 包只通过受控渠道交给目标环境；Admin ZIP 含管理凭据。 |
| S4 | `center-info.yaml`、`client.yaml`、`admin.yaml`、`credentials.txt` 权限 `0600`；目录权限 `0700` 优先。 |
| S5 | Linux 包内 `coglink-client`、`coglink-edge`、`install.sh`、`uninstall.sh` 权限 `0755`；Windows 包内 `.exe` 在 manifest 中记为 `0755`（解压后不使用 POSIX 位）；CA、manifest、`SHA256SUMS` 权限 `0644`。 |
| S6 | Edge 二进制内嵌站点配置与登记令牌。Base64 可解码，产物通过私有 Release 和授权渠道交付。 |
| S7 | 任何脚本都不得把令牌、CA 私钥或 admin 密码写入 stdout/日志；机器可读输出必须显式请求。 |
| S8 | 包内不得有 `.env`、`*.pem` 私钥、`*.key`、`device.json`、`install_id`、日志、`__pycache__`、测试夹具。 |
| S9 | 导出前后都对产物做 SHA-256 清单；导出机与交付目录不得残留未列入清单的文件。 |
| S10 | Admin 令牌轮换后停止分发旧 Admin 包；Edge 令牌轮换更新现场配置。 |

## 9. 升级与轮换语义

| 变更 | client MCP | admin | edge | center |
|---|---|---|---|---|
| client token | 编辑 `client.yaml`，重启/重连 | 不变 | 不变 | center 侧同步新 principal |
| admin token | 不变 | 编辑 `admin.yaml` | 不变 | 吊销旧 token、签发新 token |
| center 地址（client WS/API） | 编辑 `client.yaml` | 编辑 `admin.yaml` | **重新导出/重建** | 更新 center 配置 |
| center 地址（edge WS/enroll） | 不变 | 不变 | **重新导出/重建** | 更新 center 配置 |
| edge enroll token | 不变 | 不变 | 更新 `EDGE_ENROLL` 并重新构建 | 更新站点登记令牌 |
| CA 轮换 | 编辑 `client.yaml` + 换 CA 文件 | 编辑 `admin.yaml` | **重新导出/重建** | 换 CA 后重新导出全部下游包 |
| center 升级 | 通常不变 | 通常不变 | 通常不变 | 换包保留 `data/` 与 `center.yaml` |

升级规则：

- `center_id` 变更等同于新 center：所有下游包必须重新导出，不得混用旧包。
- client 或 edge 更新时原样保留 `center-info.yaml`。center 升级成功后，将该文件更新为实际部署的 center 版本，保留 `center_id`。若 CA、URL 或 API 版本变化，必须重新导出。
- 升级时若 `server.public_url` 退回 HTTP，安装会失败并要求先移走旧 center-info，避免
  继续使用声明 HTTPS 的旧导出信息。
- client/admin 的 YAML 可现场编辑，重启进程即可生效；不得通过改包内二进制绕过。
- edge 没有外部 YAML 升级路径；任何配置变更都必须重新构建 onefile。

### 9.1 从四段版本切换到三段版本

1. 按[发布命名规范](发布命名规范.md#5-迁移说明)保存旧 Release 的 tag、原始 ZIP 和校验和。停写后按现场备份流程备份 center 的 `data/`、`center.yaml`、`center-info.yaml`、`compose.yaml`、CA 和镜像，同时保存 client/admin 配置及 edge 的完整 `state/`。备份需保留原权限并存放在受控位置。
2. 核对现有 `manifest.json` 和目录名。旧四段版本、旧 tag 布局或缺少 v2 manifest 的安装，必须采用并排迁移。将新 ZIP 解到独立路径，先在下载目录执行 `sha256sum -c SHA256SUMS`，再逐包在解包目录执行同一命令。保留旧目录以便回滚。
3. 停止旧 center 服务，使用新包的 `./install.sh` 切换。按现场的 compose 配置和部署手册保留原数据路径及 `center_id`，验证 center 正常后更新 `center-info.yaml` 以及发布环境中的副本。随后按平台切换 client 和 edge，沿用已登记的 edge 状态目录，并安装新版 client-skill/admin。用各端 `--version` 和一条实际业务请求确认版本、绑定和连通性。
4. 回滚时先停止新 client/edge 与新 center。恢复旧 center 的镜像、compose 和升级前的数据及配置快照，再启动旧 center。恢复匹配的旧 center-info、发布环境副本和下游配置，最后用旧 ZIP 切回 client/edge 和 Skill。数据回滚会丢弃升级后写入，恢复前按现场流程保留新状态快照。

回滚自检命令（在对应的旧安装目录执行，用现场地址替换示例）：

```bash
sha256sum -c SHA256SUMS
docker compose ps
docker compose exec -T center python -m coglink.center --version
curl --fail --cacert images/certs/coglink-center-ca.crt https://center.example.com/admin/login
./bin/coglink-client --version
./coglink-edge --version
```

核对输出与旧发布清单中的版本一致，再验证 client 可连接且 edge 在线。Windows 使用对应的 `.exe`，edge 使用 `coglink-edge-console.exe` 查看版本。

## 10. 验证矩阵

| # | 检查 | 方法 | 失败判定 |
|---|---|---|---|
| V1 | clean-clone 可构建 | 临时 worktree 不含 `ops/packaging/edge.yaml` 等忽略文件，从提交内容执行构建/导出 | 依赖本地未跟踪文件即失败 |
| V2 | 产物文件集精确 | 解压后与第 3 节目录树逐项比对 | 多文件或少文件 |
| V3 | 禁止文件为零 | 扫描 `src/`、`Dockerfile`、`install.sh`（非 center）、`*.pem`、`.env`、日志、state、测试夹具 | 任一命中 |
| V4 | 校验和 | `sha256sum -c SHA256SUMS` | 任一不符 |
| V5 | manifest 一致 | `schema/component/version/center_id/api_version/platform` 合法；`files` 与实际文件、大小、sha256、mode 一致 | 任一不符 |
| V6 | Center 离线部署 | `docker load` + `compose up`，断网，`/admin/login=200`，镜像架构与包名一致 | 需要联网或架构不符 |
| V7 | Center 无源码 | 包内无 `Dockerfile`、`src/`、`migrations/`、`pyproject.toml`；compose 无 `build:` | 任一命中 |
| V8 | client MCP 配置 | 仅一份 `config/client.yaml`；无 MCP JSON/TOML；`load_client_config` 通过 | 多配置或解析失败 |
| V9 | admin 配置 | 仅有 `admin.yaml`；无顶层 `connect/`、`openapi/`、`prompts/`、`install.sh`、MCP | 任一命中 |
| V10 | edge 包文件集 | 按 §3.2 核对主程序、Windows PuTTY 和校验文件 | 文件缺失或多余 |
| V11 | edge 首次登记 | 直接对目标 Center 执行登记和状态检查；缺少有效令牌时构建失败 | 站点或内嵌配置错误 |
| V12 | 秘密落点 | 通用 `client-mcp` 的 `client.yaml` 不含 client token；`admin.yaml` 含 admin token；client-skill/center 不含令牌 | 令牌越界 |
| V13 | CA 一致 | `center-info.tls.ca_pem` == 各包内 CA/内嵌 CA；`openssl x509` 可解析 | 任意不一致 |
| V14 | 权限 | Linux 包内 `center-info.yaml`/`client.yaml`/`admin.yaml` 为 `0600`，二进制为 `0755`；Windows 包内 `.exe` 的 manifest `mode` 为 `0755` | 任一不符 |
| V15 | `center_id` 绑定 | 同一批导出包的 `manifest.center_id` 相同，且与 center-info 一致 | 混包 |
| V16 | Windows 产物来源 | Windows client MCP 与 edge 的 `.exe` 由 Windows runner/主机上的 PyInstaller 生成 | 使用 Linux 交叉编译或伪造 `.exe` |

### 10.1 十项产物版本断言

| 清单条目 | ZIP 内层目录名 | `manifest.json` 版本 | `--version` | `METADATA` |
|---|---|---|---|---|
| `center-amd64` | 校验器 | 校验器 | 镜像内 center | 镜像内 CogLink 发行版 |
| `center-arm64` | 校验器 | 校验器 | 镜像内 center | 镜像内 CogLink 发行版 |
| `client-mcp-linux` | 校验器 | 校验器 | Linux onefile | onefile 内 CogLink 发行版 |
| `client-mcp-windows` | 校验器 | 校验器 | Windows onefile | onefile 内 CogLink 发行版 |
| `client-skill` | 校验器 | 校验器 | 不适用，无可执行入口 | 不适用，无 Python 发行版 |
| `admin` | 校验器 | 校验器 | 不适用，无可执行入口 | 不适用，无 Python 发行版 |
| `edge-linux` | 校验器 | 校验器 | Linux onefile | onefile 内 CogLink 发行版 |
| `edge-linux-arm64` | 校验器 | 校验器 | ARM64 onefile | onefile 内 CogLink 发行版 |
| `edge-windows` | 校验器 | 校验器 | 窗口版无 stdout，检查退出码 | 窗口版 onefile 内 CogLink 发行版 |
| `edge-windows-console` | 校验器 | 校验器 | console onefile | console onefile 内 CogLink 发行版 |

Windows PR 打包验证在工作副本分别推进 client 一次、edge 两次，再编译、导出并校验 ZIP。这样能发现把 center 或另一个组件的版本写入二进制、发行元数据或 manifest 的错误。

## 11. 从 v1 四包布局迁移

已切换：`release.yaml` 是 v2 的唯一事实源（`schema: coglink.release/v2`）；
v1 四包流水线改读 `release-v1.yaml`，两份清单互不覆盖。v1 工具（`build.py` /
`assemble.py` / `verify_pack.py` / `package.py` / `make_bundle.py` / 编译包）只认
`release-v1.yaml`，v2 校验器（`tools/verify_v2_packages.py`）默认只认 `release.yaml`。

| v1 产物/内容 | v2 处置 |
|---|---|
| `coglink-client`（二进制 + `client.yaml` + CA + MCP + skills + 安装说明） | 拆为 `client-mcp` 与 `client-skill` |
| `coglink-edge`（二进制 + `install.sh`/`start.sh` + certs） | 收敛为单可执行文件包；安装/启动脚本与 certs 删除 |
| `coglink-admin`（`install.sh` + `connect/` + `openapi/` + `prompts/` + skills） | 收敛为 `admin.yaml` + `skills/coglink-admin/`；其余内容按需移入 skill 目录或删除 |
| `coglink-center`（Dockerfile + 源码 + 构建上下文） | 改为每架构镜像 tar + compose + install/uninstall + example + CA；禁止源码树 |
| `center-source` tar.gz | 从交付目录移除；源码只保留在 git/内部构建缓存 |
| `CogLink-Client-Build-*`、`CogLink-Edge-Build-*` 编译包 | 从对外交付移除；如需内部构建缓存，不得列入 release 产物 |
| `install.json` / `checksums.txt` / MD5 清单 | 由 `manifest.json` / `SHA256SUMS` 取代 |

`release.yaml` v2 的组件键固定为（顶层键是 `components`，每项带 `component` /
`platform` / `artifact` / `center_bound`）：

```yaml
schema: coglink.release/v2
version: "1.4.1"
api_version: v1
components:
  center-amd64:          { component: center,       platform: linux-amd64 }
  center-arm64:          { component: center,       platform: linux-arm64 }
  client-mcp-linux:      { component: client-mcp,   platform: linux-x86_64 }
  client-mcp-windows:    { component: client-mcp,   platform: windows-x86_64 }
  client-skill:          { component: client-skill, platform: any }
  admin:                 { component: admin,        platform: any }
  edge-linux:            { component: edge,         platform: linux-x86_64 }
  edge-linux-arm64:      { component: edge,         platform: linux-arm64 }
  edge-windows:          { component: edge,         platform: windows-x86_64 }
  edge-windows-console:  { component: edge,         platform: windows-x86_64 }
```

迁移门禁：

- v2 首次发布不得与 v1 四包产物混在同一版本目录。
- v2 的 center 包必须能被现有 `data/` 备份恢复流程接管；不改变数据库 schema。
- 保留 `release-v1.yaml` 直到 v1 流水线正式下线；任何 v1 工具都不得回读 `release.yaml`。
- Windows client MCP 与 edge 必须在 Windows runner/主机构建；不得把 Linux 产物改名
  为 `.exe` 混入 v2。

## 12. 平台矩阵

| 组件 | v2 初始平台 | 说明 |
|---|---|---|
| center | `linux-amd64`、`linux-arm64` | 每架构独立包、独立镜像 tar；缺任一架构不得发版 |
| client MCP | `linux-x86_64`、`windows-x86_64` | 每平台独立预编译包；Windows 包用 `coglink-client.exe`，不含 skills |
| client Skill | `any` | 纯文档，无平台差异 |
| admin | `any` | 纯文档 + YAML，无平台差异 |
| edge | `linux-x86_64`、`linux-arm64`、`windows-x86_64` | Linux 分架构出包，Windows 分 GUI 和 console 出包 |

Windows 说明：v2 支持 `windows-x86_64` 的 client MCP 与 edge，manifest 平台值固定为
`windows-x86_64`，可执行文件为 `.exe`。Windows PyInstaller 产物必须在 Windows
runner/主机构建；PyInstaller 不支持 Linux→Windows 交叉编译，v2 不提供交叉构建路径。
此处的 `x86` 一律指 `x86_64`（64 位）；32 位 x86 不在 v2 范围。

## 13. 待决问题

| # | 问题 | 影响 |
|---|---|---|
| Q1 | CA 私钥的生成、保管与轮换责任在发布方还是现场 center 管理员？CA 是每个 center 独立还是同一发布版本共用？ | 决定 center 包能否通用、CA 轮换时的重导出范围 |
| Q2 | 各包是否继续携带 `LICENSE` / `THIRD-PARTY-NOTICES.md`？v1 有，本次批准的 v2 包树未列出 | 影响法律合规与包树白名单 |
| Q3 | 发布索引是否继续使用现有 `coglink-index.json`，还是为 v2 引入独立索引？本文只冻结包内 `SHA256SUMS` | 影响发布目录聚合与自动化 |
