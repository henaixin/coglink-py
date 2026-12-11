# CogLink CI/CD 交付手册（site-b Runbook）

> 适用范围：center 基础包发布、center 部署、按 center 导出通用 client MCP /
> client skill / admin / edge，以及 site-b 的交付与排障。
>
> 事实来源：`.github/workflows/release-center.yml`、
> `.github/workflows/client.yml`、`.github/workflows/edge.yml`、`ops/docker/center/install.sh`、
> `ops/docker/center/gen-center-info.sh`、`docs/delivery/package-contract-v2.md`。
>
> 发布命名：`docs/delivery/发布命名规范.md`。
>
> 最后更新：2026-12-11。

## 1. 固定两段式模型

交付固定为“center 基础包 → center 部署 → per-center 导出”两段式流程，执行上拆成
A、B、C 三个阶段。已有 center 时，amd64 派发可以同时交付绑定该实例的 admin 包。

| 阶段 | 动作 | 入口 | 输出 | 关键约束 |
|---|---|---|---|---|
| A | 构建 center 基础包及 admin | `release-center.yml` | `CogLink-Center-<version>-linux-<arch>.zip`、`CogLink-Admin-<version>.zip`（仅 amd64 派发）、`SHA256SUMS`、`BUILD-REPORT.md` | 基础包不含凭据。admin 包绑定目标 center |
| B | 部署 center | 包内 `install.sh` | 运行中的 center、`data/center-info.yaml` | 部署时生成 token、admin、`center_id`；`center-info.yaml` 权限 `0600` |
| C | 按 center 导出下游包 | `client.yml`、`edge.yml` | 通用 client MCP、client skill、edge 的私有 Release | 只使用目标 center 的 `center-info.yaml`，不得跨 center 复用 |

**center 与下游组件独立验收。** 发布 center 时，同一站点的 center Release 必须
齐备 `release.yaml` 定义的 `center-amd64` 与 `center-arm64` 两套 v2 基础包及 admin，并按 §4.1
校验。发布 edge 或 client 时，在对应站点的 `clients` Release 中按本次发布
组件核齐其在 `release.yaml` 中定义的平台和资产。下游发布可复用同站点已验收的
center 及其 `center-info.yaml`，直接执行阶段 C。

| 下游平台 | v2 组件 |
|---|---|
| `linux-x86_64` | client MCP、edge |
| `linux-arm64` | edge |
| `windows-x86_64` | client MCP、edge |
| `any` | client Skill |

**构建期禁止预定义**：

- client token
- edge enroll token
- admin token
- admin password
- CA private key

这些值由 center 首次部署时的 `install.sh` / `gen-secrets.sh` 生成，随后由
`gen-center-info.sh` 汇总到 `data/center-info.yaml`。center 基础包构建只接收公开证书。admin 构建从私有 `center-delivery` Environment 读取 `CENTER_INFO_B64`。

**client MCP 已是通用包**：CI 用 `--enrollment-template` 导出，包内
`config/client.yaml` 的身份是 `__enroll__`、token 为空；同一个 center 的终端共用
这个包。每台终端由管理员执行 `coglink-center create-client-enrollment --json`
签发独立 code，再运行 `coglink-client init --enrollment-code-file code.txt` 兑换
自己的 `node_id` 与 `client_token`。一个 code 只兑换一次，过期或重复使用返回 401。
终端安装见 `docs/deployment/agent-client-install.md`，用户使用见 `docs/deployment/client-使用说明.md`。edge/admin 仍是按 center 导出、
含各自凭据的包。

旧的分工说明见 `docs/deployment/CI-CD-center.md` 与
`docs/deployment/CI-CD-per-center.md`；本文是 site-b 操作入口。

## 2. site-b 拓扑与身份边界

site-b 使用独立 center 实例、26 位 ULID、HTTPS 地址、Nginx 公开证书和 token 集合。
center tag 为 `site-b-center-v<version>`，下游默认 tag 为 `site-b-clients-v<version>-<center_id>`。
CA 私钥、部署脚本和站点凭据留在部署机。测试包只用于预发布验证。

## 3. 阶段 A：首次构建 center 包

工作流：`.github/workflows/release-center.yml`。每次构建一个架构。同一站点使用同一
tag 构建 `amd64` 和 `arm64`，工作流会聚合两个包的校验和与构建报告。

### 3.1 输入

| 输入 | 必填 | 示例 | 说明 |
|---|---|---|---|
| `version` | 是 | `1.4.0` | center 版本；决定包名与输出目录 `dist/<version>` |
| `arch` | 是 | `amd64` | choice：`amd64` / `arm64` |
| `public_url` | 是 | `https://center.example.com` | 必须是 `https://host[:port]`，不得带路径、查询串、片段或账号信息 |
| `ca_cert_b64` | 否 | `<base64 单行公开 PEM>` | 仅公开 CA/服务器证书 PEM；省略时使用仓库默认 CA |
| `release_tag` | 否 | `site-b-center-v1.4.0` | 新发版必须显式传入 `site-b-center-v<version>` |

`ca_cert_b64` 只能包含 `CERTIFICATE` 块，不能包含 `PRIVATE KEY`。生成 base64 时不要
把私钥或中间文件放进仓库：

```bash
base64 -w0 /secure/site-b/coglink-center-ca.crt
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

site-b（独立公开证书；下方为占位符，不包含真实证书内容）：

```bash
ARCH=arm64  # 再用 amd64 运行一次以补齐两套资产
SITE_B_PUBLIC_URL='https://<site-b-host>:<port>'
SITE_B_CA_B64="$(base64 -w0 /secure/site-b/coglink-center-ca.crt)"

gh workflow run release-center.yml \
  --ref master \
  -f version=1.4.0 \
  -f arch="$ARCH" \
  -f public_url="$SITE_B_PUBLIC_URL" \
  -f ca_cert_b64="$SITE_B_CA_B64" \
  -f release_tag=site-b-center-v1.4.0
```

两个架构使用同一 `site-b-center-v<version>` tag，下载时选择匹配架构的 ZIP。
amd64 派发前须在私有仓库的 `center-delivery` Environment 配置与派发版本及公网地址一致的
`CENTER_INFO_B64`。全新站点可先发布、部署 ARM64 基础包生成该文件，再派发 amd64。

查看运行结果：

```bash
gh run list --workflow release-center.yml
gh run watch <run-id>
```

## 4. 阶段 B：部署 center 并生成 center-info

1.4.x 的 v2 包使用本节流程。`tools/deploy_center.sh` 仅适用 v1 包布局。

### 4.1 下载与校验

私有仓库先认证：

```bash
gh auth login
REPO='<owner>/<repo>'
tag=site-b-center-v1.4.0
mkdir -p "release-$tag"

gh release download "$tag" \
  --repo "$REPO" \
  --dir "release-$tag" \
  --pattern 'CogLink-Center-*.zip' \
  --pattern 'CogLink-Admin-*.zip' \
  --pattern 'SHA256SUMS' \
  --pattern 'BUILD-REPORT.md'

(
  cd "release-$tag"
  sha256sum -c SHA256SUMS
)
```

center 的 `SHA256SUMS` 覆盖该 tag 下全部 center 和 admin ZIP 及 `BUILD-REPORT.md`。发布验收先
确认两个架构的基础包及 admin ZIP 均存在并列入清单，再下载全部文件校验。部署时选用
与主机架构匹配的包。

### 4.2 配置并安装

```bash
cd "release-$tag"
unzip -q "CogLink-Center-1.4.0-linux-amd64.zip"
cd "CogLink-Center-1.4.0-linux-amd64"

cp -n center.yaml.example center.yaml
chmod 600 center.yaml
```

把 `center.yaml` 的 `server.public_url` 改成该站点公网地址。必须是 HTTPS，且不带
路径、查询串或片段：

```yaml
server:
  public_url: "https://center.example.com"
```

admin 密码只在部署时设置，不能来自构建包、workflow input 或仓库：

```bash
read -r -s -p 'ADMIN_PASSWORD: ' ADMIN_PASSWORD; echo
export ADMIN_USER=admin
export ADMIN_PASSWORD

./install.sh

unset ADMIN_PASSWORD
```

`ADMIN_PASSWORD` 只在首次创建管理员时使用；已有管理员时安装脚本会跳过初始化。
不要复用示例密码，不要把密码写入命令历史、工单、聊天或日志。

安装成功后检查：

```bash
curl -sk -o /dev/null -w '%{http_code}\n' \
  https://center.example.com/admin/login
# 期望：200

stat -c '%a %n' data/center-info.yaml
# 期望：600 data/center-info.yaml
test "$(stat -c '%a' data/center-info.yaml)" = 600
```

`data/center-info.yaml` 由 `install.sh` 在首次安装成功后调用 `gen-center-info.sh`
生成，内含 client、edge enroll、admin token 与 CA。不要手工伪造、改写或提交该文件。
安装脚本还会生成 `center.yaml` 与 `data/credentials.txt`。v2 不再生成
`client.yaml` / `edge.yaml`；client、admin、edge 的配置由 `center-info.yaml`
通过导出器生成。以上文件均为敏感文件，权限 `0600`。

升级时：

- `install.sh` 保留已有 `center.yaml` 与 `data/`；不要把旧 `data/` 覆盖掉。
- 已有 `center-info.yaml` 会校验 `center_id`、URL、token、CA，并只刷新版本。
- 若 URL、CA 或 token 改变，必须重新生成 `center-info.yaml` 并重新执行阶段 C。
- 若 `server.public_url` 退回 `http://`，首次安装会跳过 center-info；已有
  `center-info.yaml` 时会直接失败。先恢复 HTTPS，再重跑安装。

## 5. 阶段 C：按 center 导出下游包

将目标 center 的 `CENTER_INFO_B64` 写入 GitHub Environment `center-delivery`，
然后按需派发 `client.yml` 或 `edge.yml`。工作流输入、secret 配置及派发命令见
[Per-center v2 出包手册](CI-CD-per-center.md)。两条线使用同一默认 tag 时，Release
聚合两个工作流产出的 ZIP 及其 `SHA256SUMS` 和 `BUILD-REPORT.md`。

`export-center-bundles.yml` 自 2026-12-11 起弃用，旧凭据门禁随 v1 归档。
旧入口仍可手动派发并写入正式 Release。

## 6. 下载与校验

### 6.1 center 包

```bash
REPO='<owner>/<repo>'
tag=site-b-center-v1.4.0
mkdir -p "release-$tag"

gh release download "$tag" \
  --repo "$REPO" \
  --dir "release-$tag" \
  --pattern 'CogLink-Center-*.zip' \
  --pattern 'CogLink-Admin-*.zip' \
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
tag='site-b-clients-v1.4.2-<center-id>'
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
unzip -q "CogLink-Client-MCP-1.4.2-linux-x86_64.zip" -d unpacked
(
  cd "unpacked/CogLink-Client-MCP-1.4.2-linux-x86_64"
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
| 凭据边界 | client token、edge enroll token、admin token、admin password 不作为基础包的构建输入。admin 和 edge 从对应 GitHub Environment 获取导出凭据 |
| Secret 边界 | `CENTER_INFO_B64` 只放在对应站点的 GitHub Environment |
| 产物边界 | 通用 client MCP 含 center 地址/CA 但不含固定 client token；edge/admin 仍含各自凭据。整个 Release 只发布到 private GitHub Release |
| 站点边界 | 不共享 center、`center_id`、token、CA、Release 或 per-center 包 |
| 轮换边界 | edge/admin 令牌、CA、URL 或版本变化后，对应旧包失效并重新导出；单个终端重置身份用新 code，不再重发 client 包 |
| admin TTL | admin token 默认 90 天；记录签发/过期时间，在到期前重新签发并重新导出 |
| 仓库边界 | 不提交 `center-info.yaml`、真实 `client.yaml`、`admin.yaml`、`credentials.txt` 或任何私钥 |

admin token 由 `install.sh` 以 `--expires-days 90` 签发。到期前必须按受控流程轮换
admin token、更新 `center-info.yaml` 与 `CENTER_INFO_B64`，然后重新派发 center amd64；
不要把已过期的 admin 包继续分发给现场。

## 8. 故障排查

| 现象 | 常见原因 | 处理 |
|---|---|---|
| `CENTER_INFO_B64 missing` | Environment 选错、secret 名称错误或未配置 | 确认 `environment=center-delivery`，并在对应 Environment 写入 secret |
| admin API 返回 401 / 包已过 TTL | admin token 过期（默认 90 天） | 重新签发 admin token，更新 center-info 与 Environment secret，使用新 tag 重新导出 |
| `center-info center_id does not match` | 派发 `center_id` 与 secret 中的 center-info 不一致 | 从目标 center 的 `data/center-info.yaml` 读取准确 ULID；不要修改 secret 绕过校验 |
| `center-info version does not match` | `version` 与 center-info 不一致 | 统一版本；升级 center 后重新生成/刷新 center-info 再导出 |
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
- [ ] 使用 site-b 独立公开证书
- [ ] `ca_cert_b64` 只含公开 PEM，不含 `PRIVATE KEY`
- [ ] `release_tag` 使用 `site-b-center-v<version>`
- [ ] 同一站点的 center Release 含 amd64 与 arm64 两个 v2 基础包、admin ZIP、`SHA256SUMS` 和 `BUILD-REPORT.md`
- [ ] `sha256sum -c SHA256SUMS` 通过

### site-b

- [ ] center 包使用 site-b 独立公开证书构建
- [ ] center 包下载并校验通过
- [ ] `center.yaml` 的 `server.public_url` 为 site-b 实际 HTTPS 地址
- [ ] `ADMIN_PASSWORD` 在部署时设置，未进入构建输入
- [ ] `/admin/login` 返回 200
- [ ] `data/center-info.yaml` 权限为 `0600`
- [ ] `CENTER_INFO_B64` 写入 `center-delivery`
- [ ] 使用独立 `center_id` 与 `site-b-center-v1.4.0` /
  `site-b-clients-v1.4.0-<center-id>`

### per-center 导出

- [ ] `version`、`center_id` 与目标 `center-info.yaml` 完全一致
- [ ] `environment` 与站点匹配
- [ ] admin token 未过期，剩余有效期满足交付窗口
- [ ] 已记录本次使用的同站点已验收 center 版本
- [ ] `clients` Release 为 private，且本次发布组件在 `release.yaml` 中定义的平台和资产均齐备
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
