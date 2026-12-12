# CogLink CI/CD 交付手册（生产环境）

> 适用范围：center 基础包发布、center 部署、按 center 导出通用 client MCP /
> client skill / admin / edge，以及生产环境的交付与排障。
>
> 事实来源：`.github/workflows/release-center.yml`、
> `.github/workflows/client.yml`、`.github/workflows/edge-linux.yml`、`.github/workflows/edge-windows.yml`、`ops/docker/center/install.sh`、
> `ops/docker/center/gen-center-info.sh`、`docs/delivery/package-contract-v2.md`。
>
> 发布命名：`docs/delivery/发布命名规范.md`。
>
> 最后更新：2026-12-11。

## 1. 固定两段式模型

交付固定为“center 基础包 → center 部署 → per-center 导出”两段式流程，执行上拆成
A、B、C 三个阶段。阶段边界不能交换：

| 阶段 | 动作 | 入口 | 输出 | 关键约束 |
|---|---|---|---|---|
| A | 构建 center 基础包 | `release-center.yml` | `CogLink-Center-<version>-linux-<arch>.zip`、`SHA256SUMS`、`BUILD-REPORT.md` | 包内不含 token、admin 密码或 CA 私钥 |
| B | 部署 center | 包内 `install.sh` | 运行中的 center、`data/center-info.yaml` | 部署时生成 token、admin、`center_id`；`center-info.yaml` 权限 `0600` |
| C | 按 center 导出下游包 | `client.yml`、`edge-linux.yml`、`edge-windows.yml`、`release-center.yml`（`arch=admin`） | 通用 client MCP、client skill、admin、edge 的私有 Release | 只使用目标 center 的 `center-info.yaml`，不得跨 center 复用 |

**center 与下游组件独立验收。** 发布 center 时，同一站点的 center Release 必须
齐备 `release.yaml` 定义的 `center-amd64` 与 `center-arm64` 两套 v2 资产，并按 §4.1
校验。发布 edge、client 或 admin 时，在对应站点的 Release 中按本次发布
组件核齐其在 `release.yaml` 中定义的平台和资产。下游发布可复用同站点已验收的
center 及其 `center-info.yaml`，直接执行阶段 C。

| 下游平台 | v2 组件 |
|---|---|
| `linux-x86_64` | client MCP、edge |
| `linux-arm64` | edge |
| `windows-x86_64` | client MCP、edge |
| `any` | client Skill、admin，由 Linux job 导出 |

**构建期禁止预定义**：

- client token
- edge enroll token
- admin token
- admin password
- CA private key

这些值由 center 首次部署时的 `install.sh` / `gen-secrets.sh` 生成，随后由
`gen-center-info.sh` 汇总到 `data/center-info.yaml`。构建工作流只接收公开证书，
不接收任何令牌或私钥。

**client MCP 已是通用包**：CI 用 `--enrollment-template` 导出，包内
`config/client.yaml` 的身份是 `__enroll__`、token 为空；同一个 center 的终端共用
这个包。每台终端由管理员执行 `coglink-center create-client-enrollment --json`
签发独立 code，再运行 `coglink-client init --enrollment-code-file code.txt` 兑换
自己的 `node_id` 与 `client_token`。一个 code 只兑换一次，过期或重复使用返回 401。
终端安装见 `docs/deployment/agent-client-install.md`，用户使用见 `docs/deployment/client-使用说明.md`。edge/admin 仍是按 center 导出、
含各自凭据的包。

旧的分工说明见 `docs/deployment/CI-CD-center.md` 与
`docs/deployment/CI-CD-per-center.md`；本文是生产环境操作入口。

## 2. 生产环境拓扑与身份边界

生产环境使用独立 center 实例、26 位 ULID、HTTPS 地址、Nginx 公开证书和 token 集合。
center、client、Linux edge 和 Windows edge 分别使用 `center-v<version>`、`client-v<version>`、
`edge-linux-v<version>` 和 `edge-windows-v<version>`。admin 使用 `center-v<version>-admin-<center_id>`。
历史下游 tag `site-b-clients-v<version>-<center_id>` 用于旧资产对照。
CA 私钥、部署脚本和站点凭据留在部署机。测试包只用于预发布验证。

## 3. 阶段 A：首次构建 center 包

工作流：`.github/workflows/release-center.yml`。每次构建一个架构。同一站点使用同一
tag 构建 `amd64` 和 `arm64`，工作流会聚合两个包的校验和与构建报告。

### 3.1 输入

| 输入 | 必填 | 示例 | 说明 |
|---|---|---|---|
| `version` | 是 | `2.0.0` | center 版本；决定包名与输出目录 `dist/<version>` |
| `arch` | 是 | `amd64` | choice：`amd64` / `arm64` |
| `public_url` | 是 | `https://center.example.com` | 必须是 `https://host[:port]`，不得带路径、查询串、片段或账号信息 |
| `ca_cert_b64` | 否 | `<base64 单行公开 PEM>` | 仅公开 CA/服务器证书 PEM；省略时使用仓库默认 CA |
| `release_tag` | 否 | `center-v2.0.0` | 默认 `center-v<version>` |

`ca_cert_b64` 只能包含 `CERTIFICATE` 块，不能包含 `PRIVATE KEY`。生成 base64 时不要
把私钥或中间文件放进仓库：

```bash
base64 -w0 /secure/deployment/coglink-center-ca.crt
```

### 3.2 明确不是构建输入

| 不是输入 | 原因 |
|---|---|
| client token | 部署阶段由 center 生成 |
| edge enroll token | 部署阶段由 center 生成 |
| admin token | 部署后由 center 签发，默认 90 天有效 |
| admin password | 部署时通过 `ADMIN_PASSWORD` 设置 |
| CA private key | 只留在 Nginx 主机 |

### 3.3 派发命令

生产环境使用独立公开证书。将示例中的地址和证书路径替换为实际值。

```bash
ARCH=arm64  # 再用 amd64 运行一次以补齐两套资产
PUBLIC_URL='https://<生产环境主机>:<端口>'
CA_B64="$(base64 -w0 /secure/deployment/coglink-center-ca.crt)"

gh workflow run release-center.yml \
  --ref master \
  -f version=2.0.0 \
  -f arch="$ARCH" \
  -f public_url="$PUBLIC_URL" \
  -f ca_cert_b64="$CA_B64" \
  -f release_tag=center-v2.0.0
```

两个架构使用同一 `center-v<version>` tag，下载时选择匹配架构的 ZIP。

查看运行结果：

```bash
gh run list --workflow release-center.yml
gh run watch <run-id>
```

## 4. 阶段 B：部署 center 并生成 center-info

三段版本的 v2 包使用本节流程。`tools/deploy_center.sh` 仅适用 v1 包布局。

### 4.1 下载与校验

私有仓库先认证：

```bash
gh auth login
REPO='<owner>/<repo>'
tag=center-v2.0.0
mkdir -p "release-$tag"

gh release download "$tag" \
  --repo "$REPO" \
  --dir "release-$tag" \
  --pattern 'CogLink-Center-*.zip' \
  --pattern 'SHA256SUMS' \
  --pattern 'BUILD-REPORT.md'

(
  cd "release-$tag"
  sha256sum -c SHA256SUMS
)
```

center 的 `SHA256SUMS` 覆盖该 tag 下全部 center zip 和 `BUILD-REPORT.md`。发布验收先
确认 `amd64` 与 `arm64` 两个 zip 均存在并列入清单，再下载全部文件校验。部署时选用
与主机架构匹配的包。

### 4.2 配置并安装

```bash
cd "release-$tag"
unzip -q "CogLink-Center-2.0.0-linux-amd64.zip"
cd "CogLink-Center-2.0.0-linux-amd64"

cp -n center.yaml.example center.yaml
chmod 600 center.yaml
```

把 `center.yaml` 的 `server.public_url` 改成该站点公网地址。必须是 HTTPS，且不带
路径、查询串或片段：

```yaml
server:
  public_url: "https://center.example.com"
```

按 `center.yaml.example` 的说明在部署主机填好 `tokens.edge_enroll`、`tokens.admin`
和管理员密码，保持 `center.yaml` 权限为 `0600`。然后运行 `./install.sh`。运行配置和密码保存在部署主机。

安装成功后检查：

```bash
curl -sk -o /dev/null -w '%{http_code}\n' \
  https://center.example.com/admin/login
# 期望：200

stat -c '%a %n' data/center-info.yaml
# 期望：600 data/center-info.yaml
test "$(stat -c '%a' data/center-info.yaml)" = 600
```

`install.sh` 在 HTTPS 部署成功后调用同目录的 `gen-center-info.sh`，写入
`data/center-info.yaml`。文件含站点身份、地址、公开 CA，`tokens` 只有 `client_id`。

升级时保留 `center.yaml` 与 `data/`。已有清单由安装器调用 `--verify --refresh-version`
校验身份、地址、CA 和客户端标识，然后原子替换旧清单，保留 `center_id`，去掉旧令牌字段。
直调生成器时使用下列命令，`CENTER_VERSION` 为实际部署版本，`SITE_CA` 为受信任的站点 CA 路径。

```bash
./gen-center-info.sh --center-yaml center.yaml --ca-file "$SITE_CA" \
  --out data/center-info.yaml --version "$CENTER_VERSION" --verify --refresh-version
```

Edge 或 Admin 令牌轮换后仍可通过清单校验。若地址、CA 或 `client_id` 发生预期变更，
确认原 `center_id` 后，以 `--force --center-id "$CENTER_ID"` 重生成清单并刷新站点输入。
若 `server.public_url` 退回 `http://`，首次安装会跳过生成，已有清单时安装会失败并保留旧文件。

## 5. 阶段 C：按站点导出下游包

| 产物 | 构建时实际读取的文件 | 消费字段与运行时输入 |
|---|---|---|
| Center 安装 ZIP | `release-center.yml` 调用 `tools/build_center_package.py`，读取并打包 `ops/docker/center/center.yaml.example` | 构建器把派发的 `public_url` 写入示例的 `server.public_url`。部署时由站点提供实际的 `center.yaml`。 |
| Client MCP（Linux/Windows） | `client.yml` 解码 `CENTER_INFO_PUBLIC_B64` 到临时 `center-info.yaml`，传给 `tools/export_client_mcp_v2.py` | `schema`、`version`、`center_id`、`api_version`、`server.public_url`、`server.api_url`、`server.client_ws_url`、`tls.verify`、`tls.ca_pem`，并校验 `tokens.client_id`。包内为登记模板，终端凭据在首次激活时兑换。 |
| client-skill | `client.yml` 从同一来源生成临时 `center-info.yaml`，传给 `tools/export_skills_v2.py --step client-skill` | `schema`、`version`、`center_id`、`api_version`，并校验 `tokens` 仅含 `client_id`。ZIP 内不含 `tokens.*`。 |
| Edge（Linux x86_64/ARM64、Windows GUI/console） | `edge-linux.yml`、`edge-windows.yml` 解码同一元数据，导出器渲染临时 `edge.yaml` 供 `tools/build.py` 内嵌 | `schema`、`version`、`center_id`、`api_version`、`server.public_url`、`server.edge_ws_url`、`server.edge_enroll_url`、`tls.verify`、`tls.ca_pem`，并校验 `tokens` 键集。内嵌 `tokens.edge_token` 为占位符。首次登记前，在可执行文件旁配置完整的独立 `edge.yaml`，其中 `tokens.edge_token` 取自站点 `center.yaml` 的 `tokens.edge_enroll`。 |
| Admin ZIP | `release-center.yml` 的 `arch=admin` 解码 `CENTER_INFO_PUBLIC_B64` 到临时 `center-info.yaml`，另将 `ADMIN_TOKEN` 写入临时单行文件，经 `--admin-token-file` 传入 | `schema`、`version`、`center_id`、`api_version`、`server.public_url`、`tls.ca_pem`，并校验 `tokens.client_id`。独立提供的 Admin 令牌写入私有 Admin ZIP 的 `admin.yaml`。 |

按站点执行切换：

1. 在维护者控制的环境准备独立的 Admin 令牌和 Edge 运行时配置。用新版安装器或上面的迁移命令生成公开清单，检查 `center_id` 与旧清单一致，`tokens` 的键集只有 `client_id`。
2. 将 `CENTER_INFO_PUBLIC_B64` 写入相应的 GitHub Environment，例如 `center-site-b`。用 `gh secret set CENTER_INFO_PUBLIC_B64 --env "$ENVIRONMENT" --repo "$REPO" < <(base64 < data/center-info.yaml | tr -d '\n')` 从文件读取。分别为需要导出 Admin 的站点环境配置 `ADMIN_TOKEN`。先保留旧 Secret 供回滚到旧版工作流时使用。
3. 用实际的 `center_version`、`center_id` 和各组件版本验收 Client、Edge 和独立 Admin 的构建。解包检查 Client 与 Edge 无真实令牌；用独立 `edge.yaml` 验证首次登记；检查 Admin 包仅在 `admin.yaml` 中携带对应令牌。
4. `export-center-bundles.yml` 仍为已弃用的手动入口，只适用于 Center、Client、Edge 使用同一发布版本的组合导出。继续使用该入口的站点用相同的公开元数据和独立 Admin Secret 验证它，Windows-only 派发无 Admin 导出。待全部在用入口和回滚范围确认后，再移除旧的共享 Secret。

正式工作流发布到私有仓库 Release，提供 ZIP、`SHA256SUMS` 和 `BUILD-REPORT.md`。
派发参数参见 [Per-center v2 出包手册](CI-CD-per-center.md)，凭据输入以本节为准。

## 6. 下载与校验

### 6.1 center 包

```bash
REPO='<owner>/<repo>'
tag=center-v2.0.0
mkdir -p "release-$tag"

gh release download "$tag" \
  --repo "$REPO" \
  --dir "release-$tag" \
  --pattern 'CogLink-Center-*.zip' \
  --pattern 'SHA256SUMS' \
  --pattern 'BUILD-REPORT.md'

(
  cd "release-$tag"
  sha256sum -c SHA256SUMS
)
```

### 6.2 per-center 包

```bash
REPO='<owner>/<repo>'
tag=client-v2.0.0
mkdir -p "release-$tag"

gh release download "$tag" \
  --repo "$REPO" \
  --dir "release-$tag"

(
  cd "release-$tag"
  sha256sum -c SHA256SUMS
)
```

校验规则：

- `SHA256SUMS` 覆盖该 Release 全部的 zip 与 `BUILD-REPORT.md`；必须下载清单中的全部
  文件后再执行 `sha256sum -c`。
- 私有仓库的 Release asset 需要认证；未登录 `gh` 或缺少 `repo` 读权限时，下载会
  失败或表现为 404。
- 解压后还必须校验包内清单：

```bash
unzip -q "CogLink-Client-MCP-2.0.0-linux-x86_64.zip" -d unpacked
(
  cd "unpacked/CogLink-Client-MCP-2.0.0-linux-x86_64"
  sha256sum -c SHA256SUMS
)
```

Windows 可用 Git Bash 执行同样的 `sha256sum -c SHA256SUMS`；没有 Git Bash 时至少用
`Get-FileHash -Algorithm SHA256` 与清单逐项比对。校验和不证明来源可信，只证明内容
未损坏，传输仍需受控渠道。

通用 client MCP 包解压后 `config/client.yaml` 的 `client.id`、`client.name` 与
`knowledge.node_id` 都是 `__enroll__`，`credentials.token` 为空，这是预期值。
不要把 token 手工写进包后再分发；每台终端应先领取 code：

```bash
coglink-center create-client-enrollment \
  --config /etc/coglink/center.yaml \
  --name "门店 A-收银机" \
  --ttl-hours 24 \
  --json
```

终端拿到 code 后执行：

```bash
coglink-client init \
  --config config/client.yaml \
  --enrollment-code-file code.txt
coglink-client doctor --config config/client.yaml
```

成功后会写入该终端专属的 `node_id` 与 `client_token`（`0600`），并删除 code 文件。

## 7. 安全规则

| 规则 | 要求 |
|---|---|
| 证书边界 | 构建输入只允许公开证书 PEM；CA/Nginx 私钥只留在 Nginx 主机 |
| 凭据边界 | Client 与 Edge 构建只读取站点元数据；Admin 导出单独读取 Admin 令牌；管理员密码只在部署时设置 |
| Secret 边界 | `CENTER_INFO_PUBLIC_B64` 和 `ADMIN_TOKEN` 仅写入对应的 GitHub Environment |
| 产物边界 | 通用 client MCP 含 center 地址/CA 但不含固定 client token；Edge 含登记占位符，Admin 含独立管理令牌。整个 Release 只发布到 private GitHub Release |
| 站点边界 | 不共享 center、`center_id`、token、CA、Release 或 per-center 包 |
| 轮换边界 | Edge 令牌轮换更新现场 `edge.yaml`；Admin 轮换更新 `ADMIN_TOKEN` 并重新导出；CA、URL 或版本变化刷新元数据；终端重置使用新 code |
| admin TTL | admin token 默认 90 天；记录签发/过期时间，在到期前重新签发并重新导出 |
| 仓库边界 | 不提交 `center-info.yaml`、真实 `client.yaml`、`admin.yaml`、`credentials.txt` 或任何私钥 |

## 8. 故障排查

| 现象 | 常见原因 | 处理 |
|---|---|---|
| `CENTER_INFO_PUBLIC_B64 missing` 或 `ADMIN_TOKEN missing` | Environment 选错、secret 名称错误或未配置 | 确认派发选择了目标站点的 Environment，例如 `environment=center-site-b`，并在该 Environment 写入所需 secret |
| admin API 返回 401 / 包已过 TTL | admin token 过期（默认 90 天） | 重新签发 admin token，更新 `ADMIN_TOKEN` 并使用新 tag 重新导出 |
| `center-info center_id does not match` | 派发 `center_id` 与 secret 中的 center-info 不一致 | 从目标 center 的 `data/center-info.yaml` 读取准确 ULID；不要修改 secret 绕过校验 |
| `center-info version does not match` | `center_version` 与 center-info 不一致 | 使用现场 center 版本；升级 center 后刷新 center-info |
| CA 不一致 / TLS 校验失败 | 使用了错误的 CA、Nginx 证书轮换，或 center-info 未刷新 | 用该站点公开证书重建 center 包并更新 center-info，再重新导出全部下游包；不要长期关闭 TLS 校验 |
| HTTP `public_url` 导致跳过 center-info | `server.public_url` 不是 HTTPS | 配置 HTTPS 反向代理并改成 `https://host[:port]`，再重跑 `install.sh` |
| 已有 center-info 但 public_url 改成 HTTP，安装失败 | 防止导出信息与运行配置不一致 | 恢复 HTTPS；确认旧包不再使用后，才备份并移走 `data/center-info.yaml` |
| Windows 构建失败或找不到 PySide6 | `uv sync` 失败、Windows runner 环境异常 | 查看 `build-client-windows` 或 `build-edge-windows` job，按需重跑对应工作流 |
| `private repository required` | 仓库被设为 public | 恢复 private；public 仓库不得导出含凭据的 per-center 包 |
| Release 404 / 下载失败 | private 仓库未认证、tag 拼写错误或 Release 未创建 | 执行 `gh auth login`，检查 `gh release list` 与 release tag |
| `sha256sum -c` 缺文件 | 只下载了部分架构或部分 assets | 重新下载该 Release 全部 zip、`SHA256SUMS` 与 `BUILD-REPORT.md` 后再校验 |
| 终端 `init` 返回 401 | 登记码已使用、过期，或被复制到第二台终端 | 为每台终端单独签发 code；必要时加 `--force` 重置该终端身份 |
| 终端 `init` 返回 400 | client 包与 center 版本不匹配 | 下载该 center 对应版本的通用 client MCP 包后重试 |
| 站点 IP 不可达 / CI 冒烟失败 | 站点 IP 从 CI 网络不可路由 | 不把公网 `curl` 当作 CI 门禁；在部署主机本地验证 `/admin/login`，由站点 owner 做最终连通性验收 |

## 9. 交付检查清单

### 首次 center 构建

- [ ] 确认 `version`、`arch`、`public_url` 与站点对应关系
- [ ] 使用生产环境的公开证书
- [ ] `ca_cert_b64` 只含公开 PEM，不含 `PRIVATE KEY`
- [ ] `release_tag` 使用 `center-v<version>`
- [ ] 同一站点的 center Release 含 amd64 与 arm64 两个 v2 zip、`SHA256SUMS` 和 `BUILD-REPORT.md`
- [ ] `sha256sum -c SHA256SUMS` 通过

### 生产环境

- [ ] center 包使用生产环境的公开证书构建
- [ ] center 包下载并校验通过
- [ ] `center.yaml` 的 `server.public_url` 为生产环境的实际 HTTPS 地址
- [ ] `ADMIN_PASSWORD` 在部署时设置，未进入构建输入
- [ ] `/admin/login` 返回 200
- [ ] `data/center-info.yaml` 权限为 `0600`
- [ ] `CENTER_INFO_PUBLIC_B64` 写入目标站点环境，Admin 导出环境已配置 `ADMIN_TOKEN`
- [ ] 使用独立 `center_id` 与 [各组件的 Release tag](../delivery/发布命名规范.md)

### per-center 导出

- [ ] `center_version`、`center_id` 与目标 `center-info.yaml` 一致，`version` 与本组件清单一致
- [ ] `environment` 与站点匹配
- [ ] admin token 未过期，剩余有效期满足交付窗口
- [ ] 已记录本次使用的同站点已验收 center 版本
- [ ] client 或 edge Release 为 private，且本次发布组件在 `release.yaml` 中定义的平台和资产均齐备
- [ ] client MCP 包内身份为 `__enroll__`、token 为空，manifest 为
  `secrets.embedded=false` / `secrets.rotation=enrollment`
- [ ] 下载后 `sha256sum -c SHA256SUMS` 与包内 `SHA256SUMS` 均通过
- [ ] 已记录 release tag、center_id、版本、admin token 到期日与交付去向

## 10. 已知限制与残留风险

- CI 构建无法覆盖真实 `/admin/login`、WebSocket 和业务链路；
  交付时必须由部署主机与站点 owner 完成现场验收。
- admin token 默认 90 天到期，轮换依赖人工重新签发、更新 secret 和重新导出。
- center zip 与 per-center zip 的文件名不包含站点；下载时按 release tag 和 `center_id` 确认归属。
- 三个工作流均为 `workflow_dispatch`，发布由人工派发；tag 唯一性、站点归属和旧包
  撤销需要发布人按本清单确认。
