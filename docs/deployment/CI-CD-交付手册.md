# CogLink CI/CD 交付手册（生产环境）

> 适用范围：center 基础包发布、center 部署、按 center 导出通用 client MCP /
> client skill / admin / edge，以及生产环境的交付与排障。
>
> Edge 运行配置见[交付与部署手册](交付与部署手册.md#442-edge-单文件的构建与配置)。
>
> 事实来源：`.github/workflows/release-center.yml`、
> `.github/workflows/client.yml`、`.github/workflows/edge-linux.yml`、`.github/workflows/edge-windows.yml`、`ops/docker/center/install.sh`、
> `tools/prepare_release_center_info.py`、`docs/delivery/package-contract-v2.md`。
>
> 发布命名：`docs/delivery/发布命名规范.md`。
>
> 最后更新：2026-12-29。

## 1. 固定两段式模型

交付固定为“center 基础包 → center 部署 → per-center 导出”两段式流程，执行上拆成
A、B、C 三个阶段。阶段边界不能交换：

| 阶段 | 动作 | 入口 | 输出 | 关键约束 |
|---|---|---|---|---|
| A | 构建 center 基础包 | `release-center.yml` | `CogLink-Center-<version>-linux-<arch>.zip`、`SHA256SUMS`、`BUILD-REPORT.md` | 包内不含 token、admin 密码或 CA 私钥 |
| B | 部署 center | 包内 `install.sh` | 运行中的 center | 部署机保存 `data/center.yaml` 和实例凭据 |
| C | 按 center 导出下游包 | `client.yml`、`edge-linux.yml`、`edge-windows.yml`、`release-center.yml`（`arch=admin`） | 通用 client MCP、client skill、admin、edge 的 GitHub Release | Client 与 Admin 用占位地址，Edge 用目标站点元数据及登记令牌。三者均可按需加载站点 CA |

**center 与下游组件独立验收。** 发布 center 时，同一站点的 center Release 必须
齐备 `release.yaml` 定义的 `center-amd64` 与 `center-arm64` 两套 v2 资产，并按 §4.1
校验。发布 edge、client 或 admin 时，在对应站点的 Release 中按本次发布
组件核齐其在 `release.yaml` 中定义的平台和资产。下游发布可复用同站点已验收的
center，直接执行阶段 C。

| 下游平台 | v2 组件 |
|---|---|
| `linux-x86_64` | client MCP、edge |
| `linux-arm64` | edge |
| `windows-x86_64` | client MCP、edge |
| `any` | client Skill、admin，由 Linux job 导出 |

**构建期禁止预定义**：

- client token
- admin token
- admin password
- CA private key

站点管理员配置运行态令牌。Center 构建读取 `public_url`。Edge 构建另用 `EDGE_ENROLL`。

**Client MCP 是通用包。** `center.ws_url` 与 `center.api_url` 使用 `center.example.invalid`，包内
`config/client.yaml` 的身份是 `__enroll__`、token 为空；同一个 center 的终端共用
这个包。每台终端由管理员执行 `coglink-center create-client-enrollment --json`
签发独立 code。编辑 `config/client.yaml` 填写目标域名及端口，再运行 `coglink-client init --enrollment-code-file code.txt` 兑换
自己的 `node_id` 与 `client_token`。一个 code 只兑换一次，过期或重复使用返回 401。
终端安装见 `docs/deployment/agent-client-install.md`，用户使用见 `docs/deployment/client-使用说明.md`。

旧的分工说明见 `docs/deployment/CI-CD-center.md` 与
`docs/deployment/CI-CD-per-center.md`；本文是生产环境操作入口。

## 2. 生产环境拓扑与身份边界

生产环境使用独立 center 实例、26 位 ULID、HTTPS 地址、反向代理管理的站点证书和 token 集合。
Center 基础包使用 `center-v<version>`。站点包的标题和默认 tag 采用派发时选择的 `environment`。
Client 使用 `client-v<version>-<environment>`，Linux 和 Windows Edge 分别使用
`edge-linux-v<version>-<environment>` 和 `edge-windows-v<version>-<environment>`。
Admin 使用 `center-v<version>-admin-<center_id>-<environment>`。显式指定的合法 `release_tag` 优先。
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
| `environment` | 否 | `site-b` | 默认 `site-b`，存放构建期输入的 GitHub Environment |
| `release_tag` | 否 | `center-v2.0.0` | 默认 `center-v<version>` |

`CA_CRT` 和 `ca_sha256` 是可选的站点信任锚输入。提供 CA 时，指纹可用于 Client、Edge 和 Admin 构建校验。

### 3.2 明确不是构建输入

| 不是输入 | 原因 |
|---|---|
| client token | 部署阶段由 center 生成 |
| edge enroll token | 部署阶段由 center 生成 |
| admin token | 部署后由 center 签发，默认 90 天有效 |
| admin password | 部署时通过 `ADMIN_PASSWORD` 设置 |
| CA private key | 只留在 Nginx 主机 |

### 3.3 派发命令

将示例中的地址替换为生产环境地址。

```bash
ARCH=arm64  # 再用 amd64 运行一次以补齐两套资产
PUBLIC_URL='https://<生产环境主机>:<端口>'

gh workflow run release-center.yml \
  --ref master \
  -f version=2.0.0 \
  -f arch="$ARCH" \
  -f public_url="$PUBLIC_URL" \
  -f release_tag=center-v2.0.0
```

两个架构使用同一 `center-v<version>` tag，下载时选择匹配架构的 ZIP。

### 3.4 Center 2.3.3 发布示例

派发前先同步并核对版本清单。`release.yaml` 的顶层 `version`、
`center-amd64.version` 与 `center-arm64.version` 必须都是 `2.3.3`。client 和 edge 的版本项保留各自当前版本，不能随 Center 发布一起改动。admin
与 Center 共享版本组，必须与 Center 保持一致。

`site-b` 是本轮 Center 构建使用的 GitHub Environment。两个架构必须在同一个
`center-v2.3.3` tag 下分别构建，且每次都提供生产环境的 `public_url`：

```bash
PUBLIC_URL='https://<生产环境主机>:<端口>'

gh workflow run release-center.yml --ref master \
  -f version=2.3.3 -f arch=amd64 \
  -f public_url="$PUBLIC_URL" -f environment=site-b \
  -f release_tag=center-v2.3.3

gh workflow run release-center.yml --ref master \
  -f version=2.3.3 -f arch=arm64 \
  -f public_url="$PUBLIC_URL" -f environment=site-b \
  -f release_tag=center-v2.3.3
```

两次运行完成后，先按 §4.1 下载并校验同一 tag 下的两个 Center ZIP，再继续部署。
只生成其中一个架构的资产不满足 Center 完整发布门禁。

### 3.5 发版实操清单（2026-12-14 `2.3.0` 复盘补充）

以下五步按顺序做，可以避免 `2.3.0` 那轮出现的全部返工。

1. **版本号只能通过工具改**。`uv run python tools/version_bump.py --component center --impact minor`
   会同步 `pyproject.toml`、`uv.lock`、`release.yaml`（顶层 + 10 个组件）。手改 `release.yaml`
   会被两道断言挡住：`tests/unit/test_version.py` 的「三处版本同源」与
   `tests/unit/test_verify_v2_packages.py:407` 的仓库清单版本断言；后者是硬编码的，必须随 bump 一起改。
2. **按站点选择 CA**。使用默认信任库时省略 `CA_CRT` 和 `ca_sha256`。使用自定义 CA 时，可先运行模板检查并核对指纹。

   ```bash
   gh workflow run release-center.yml --ref master \
     -f version="$CENTER_VERSION" -f arch=admin \
     -f environment="$SITE" -f center_id="$CENTER_ID" \
     -f validate_template_only=true
   gh run view <run-id> --log | grep 'Release CA SHA-256'
   ```

   提供 CA 时，输出中的 64 位十六进制值是该证书的 SHA-256 指纹。默认信任模式下指纹为空。
3. **核对 Admin 的站点身份**。`arch=admin` 从所选环境的 `CONFIG.center_id` 读取站点 ID。
   如果手动填写 `center_id`，它必须与配置一致。
4. **堆叠 PR 的分支不能先删**。若 B 的 base 是 A 的分支，`gh pr merge A --delete-branch`
   会让 GitHub 静默 `CLOSED` 掉 B。删除前先把 B 的 base 改成 `master`，或先合 B。
   分支含「已被 squash 合并的上游提交」时，rebase 需要 `git rebase --skip` 跳过这些重复提交，
   否则会得到一堆同义冲突。
5. **本地验包不要依赖 `gh release download`**。大资产在某些网络下会被截断（`unzip` 报
   `End-of-central-directory signature not found`），此时用 `gh api /releases` 的 `size` 字段
   对照，或直接在 runner 上验。

查看运行结果：

```bash
gh run list --workflow release-center.yml
gh run watch <run-id>
```

## 4. 阶段 B：部署 center

三段版本的 v2 包使用本节流程。`tools/deploy_center.sh` 仅适用 v1 包布局。

### 4.1 下载与校验

私有仓库先认证（public 仓库可跳过）：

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

按[交付与部署手册 §6.1](交付与部署手册.md#61-包与解压布局)填写实例 HTTPS 地址、准备凭据并运行安装。Release 的 `BUILD-REPORT.md` 记录真实站点地址，Center ZIP 仅含占位域名。升级前备份整个 `data/`。

## 5. 阶段 C：按站点导出下游包

| 产物 | 构建输入 | 凭据来源 |
|---|---|---|
| Center 安装 ZIP | 版本、架构、`public_url` | 部署机 `data/center.yaml` |
| Client MCP | 版本、可选 `CA_CRT`、占位域名、清单用 `center_id` | 编辑地址后首次激活，兑换终端令牌 |
| Client Skill | 版本、清单用 `center_id` | 无凭据 |
| Edge | 版本、`CONFIG` 中的站点 URL 和 `center_id`、`EDGE_ENROLL`，另可提供 `CA_CRT` | 登记令牌随配置编入可执行文件 |
| Admin ZIP | 版本、可选 `CA_CRT`、占位域名、清单用 `center_id` 与可选 `ca_sha256` | 部署时复制到外置 `admin.yaml`，填入 `center.api_base` 和实际管理令牌 |

派发时将 `environment` 设为目标站点。Client、Edge 和 Admin 的新包都启用 `tls_verify: true`。

| 站点证书 | 环境 Secret `CA_CRT` | 派发输入 `ca_sha256` | 产物 |
|---|---|---|---|
| 终端默认信任的公网证书 | 省略或留空 | 留空 | 省略 `center.ca_pem`，由 TLS 库验证证书链和主机名 |
| 需要额外信任的私有或自签 CA | 一张完整的公开 PEM 证书，保留换行 | 可选，核对该证书的 DER SHA-256 指纹 | 将证书写入 `center.ca_pem` |

切换到默认信任时，检查旧版外置配置和 `COGLINK__CENTER__CA_PEM` 是否仍指定旧 CA。
已登记终端保留身份与凭据。Edge 首次自动登记要求外置配置的地址及 TLS 设置与内嵌配置一致。
验收 Edge ZIP 内的可执行文件时，用
`coglink-edge enroll` 验证首次登记。Edge 的全体单批次轮换见[交付与部署手册](交付与部署手册.md#53-edge-登记令牌轮换全体单批次)。

组合入口 `export-center-bundles.yml` 已弃用，只保留手动派发。Center、Client、Edge 的发布版本一致时可用该入口。
Admin 仍只由私有仓库中运行的 Linux 组合出包作业导出。

各入口发布 ZIP、`SHA256SUMS` 和 `BUILD-REPORT.md`，Release 继承仓库可见性。

| 入口 | 仓库可见性 |
|---|---|
| `client.yml`、`release-center.yml` 的 Center 与 Admin 模板发布 | public 或 private。 |
| `edge-linux.yml`、`edge-windows.yml` | public 或 private。 |
| 已弃用的 `export-center-bundles.yml` | CORE-82 已移除此入口的 private 门禁。公开 Release 资产可匿名下载，组合导出的 Edge ZIP 含登记令牌；组合入口仍只在私有仓库的 `linux` 和 `all` 派发中包含 Admin 模板。 |

派发参数参见 [Per-center v2 出包手册](CI-CD-per-center.md)，凭据输入以本节为准。

> **风险声明（已接受）**：Edge 在可执行文件内以 Base64 携带配置与登记令牌，取得二进制即可还原令牌。登记令牌需要保密的站点应通过私有 Release 向获授权的部署人员分发，并控制二进制的访问。通过公开 Release 分发时，包内信息应视为已公开。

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
tag=client-v2.0.0-site-b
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
- 公开 Release 可匿名下载，下载者可从 Edge 单文件中提取内嵌登记令牌（见第 5 节风险声明）。
- 私有仓库的 Release asset 需要认证；未登录 `gh` 或缺少 `repo` 读权限时，下载会
  失败或表现为 404。public 仓库的 Release asset 可匿名下载，凭据边界见第 5 节。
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
| 证书边界 | 构建时仅按需提供公开 CA 证书 PEM。站点私钥由反向代理管理，CA 私钥由签发方保管 |
| 凭据边界 | Client 部署时填写地址并兑换令牌，Edge 构建读取 `EDGE_ENROLL`，Admin 运行时读取外置配置 |
| Secret 边界 | `EDGE_ENROLL` 通过对应的 GitHub Environment 注入 |
| 产物边界 | 通用 Client MCP 含占位地址和可选的站点 CA，终端登记后才取得 client token。Edge 在可执行文件中以 Base64 携带配置及登记令牌。Admin 模板使用令牌占位符。各入口的可见性见第 5 节。 |
| 站点边界 | 不共享 center、`center_id`、token、CA、Release 或 per-center 包 |
| 轮换边界 | Edge 令牌轮换后更新 `EDGE_ENROLL` 并重新构建；Admin 轮换更新外置 `admin.yaml`；CA、URL 或版本变化刷新元数据；终端重置使用新 code |
| admin TTL | admin token 默认 90 天；记录签发和过期时间，在到期前重新签发并更新外置 `admin.yaml` |
| 仓库边界 | 不提交 `center-info.yaml`、真实 `client.yaml`、`admin.yaml`、`credentials.txt` 或任何私钥 |

### 7.1 发版环境与 secret 矩阵

| Environment | 必须提供 | 谁在用 |
|---|---|---|
| `site-b` | `CONFIG`、`EDGE_ENROLL`，`CA_CRT` 可选 | `release-center.yml`（center 与 `arch=admin`）、`client.yml`、`edge-linux.yml`、`edge-windows.yml` 的默认环境 |
| `edge` | `EDGE_ENROLL` | 历史环境，缺少 Edge 发版所需的 `CONFIG` |
| `center-delivery` | — | 已弃用：没有任何 secret，也不再是任何工作流的默认值 |

核对某个环境实际有哪些 secret（只列出名字，不显示值）：

```bash
gh api repos/<owner>/<repo>/environments/site-b/secrets --jq '.secrets[].name'
```

四个发版工作流在派发时先跑 `preflight`：所选 Environment 缺必需项时，30 秒内以
`Missing environment secrets` 失败并打印补法（`gh secret set <NAME> --env <env>`），不再等到构建阶段
才报 `EDGE_ENROLL is required to build Edge`，而证书输入会在实际提供或指纹核对时验证。

## 8. 故障排查

| 现象 | 常见原因 | 处理 |
|---|---|---|
| `Missing environment secrets` | 派发所选的 Environment 缺 secret（`preflight` 作业） | 按错误信息里的 `gh secret set <NAME> --env <env>` 补齐后重派 |
| `Replacing draft release … left behind by an earlier run` | 上一次派发失败留下了同名 draft（tag 被占住） | 正常提示：`prepare` 会自动替换陈旧 draft 并继续，无需手工清理；「Re-run failed jobs」也不会被它卡住 |
| `Release tag … is already used by the published release …` | 同名 release 已经正式发布，不能自动覆盖 | 按错误输出的 `gh api -X DELETE repos/<owner>/<repo>/releases/<id>` 确认后删除，或换一个 tag |
| 缺少 CA 证书，无法核对 `ca_sha256` | 指定了指纹但缺少 CA | 使用站点 CA 时补充对应的 PEM，使用默认信任库时移除指纹输入 |
| `EDGE_ENROLL is required to build Edge` | Edge 发布的 Environment 缺少登记令牌 | 在所选 Environment 设置有效的 `EDGE_ENROLL` |
| `CONFIG is required` | Edge 发布的 Environment 缺少站点配置 | 确认所选 Environment（默认 `site-b`）已设置 `CONFIG` |
| admin API 返回 401 / 令牌已过 TTL | admin token 过期（默认 90 天） | 重新签发 admin token，更新外置 `admin.yaml` |
| `CONFIG center_id does not match CENTER_ID` | Edge 派发 `center_id` 与站点 `CONFIG` 不一致 | 核对目标站点的 ULID 和派发选用的 Environment |
| Client 提示 `center.example.invalid` | 客户端仍使用占位地址 | 编辑 `config/client.yaml` 的两个 Center URL，再执行登记或启动 |
| CA 不一致 / TLS 校验失败 | 使用了错误的 CA、Nginx 证书轮换，或 GitHub Environment 中的 CA 未更新 | 更新该站点 `CA_CRT`，重建受影响的包；不要长期关闭 TLS 校验 |
| Windows 构建失败或找不到 PySide6 | `uv sync` 失败、Windows runner 环境异常 | 查看 `build-client-windows` 或 `build-edge-windows` job，按需重跑对应工作流 |
| SHA256 指纹不符 | 提供的 CA 与预期指纹不匹配 | 核对所选站点和该 CA 的 DER SHA-256 指纹 |
| Release 404 / 下载失败 | private 仓库未认证，或 tag 拼写错误、Release 未创建 | 执行 `gh auth login`（public 仓库可跳过），检查 `gh release list` 与 release tag |
| `sha256sum -c` 缺文件 | 只下载了部分架构或部分 assets | 重新下载该 Release 全部 zip、`SHA256SUMS` 与 `BUILD-REPORT.md` 后再校验 |
| 终端 `init` 返回 401 | 登记码已使用、过期，或被复制到第二台终端 | 为每台终端单独签发 code；必要时加 `--force` 重置该终端身份 |
| 终端 `init` 返回 400 | client 包与 center 版本不匹配 | 下载该 center 对应版本的通用 client MCP 包后重试 |
| 站点 IP 不可达 / CI 冒烟失败 | 站点 IP 从 CI 网络不可路由 | 不把公网 `curl` 当作 CI 门禁；在部署主机本地验证 `/admin/login`，由站点 owner 做最终连通性验收 |

## 9. 交付检查清单

### 首次 center 构建

- [ ] 确认 `version`、`arch`、`public_url` 与站点对应关系
- [ ] `release_tag` 使用 `center-v<version>`
- [ ] 同一站点的 center Release 含 amd64 与 arm64 两个 v2 zip、`SHA256SUMS` 和 `BUILD-REPORT.md`
- [ ] `sha256sum -c SHA256SUMS` 通过

### 生产环境

- [ ] 反向代理提供与生产域名匹配的证书和完整的中间证书链
- [ ] center 包下载并校验通过
- [ ] `data/center.yaml` 的 `server.public_url` 为生产环境的实际 HTTPS 地址
- [ ] `ADMIN_PASSWORD` 在部署时设置，未进入构建输入
- [ ] `/admin/login` 返回 200
- [ ] 使用独立 `center_id` 与 [各组件的 Release tag](../delivery/发布命名规范.md)

### per-center 导出

- [ ] 下游派发的 `center_id` 与目标站点一致，`version` 与本组件清单一致
- [ ] `environment` 与站点匹配
- [ ] 默认信任模式下省略 CA 和指纹。自定义 CA 模式下核对产物中的 CA，若填写指纹则须匹配
- [ ] 已准备外置 `admin.yaml` 并填入有效管理令牌
- [ ] 已记录本次使用的同站点已验收 center 版本
- [ ] 仓库可见性符合所用发布入口的要求，`release.yaml` 中该组件的平台和资产均齐备
- [ ] client MCP 包内身份为 `__enroll__`、token 为空，manifest 为
  `secrets.embedded=false` / `secrets.rotation=enrollment`
- [ ] 下载后 `sha256sum -c SHA256SUMS` 与包内 `SHA256SUMS` 均通过
- [ ] 已记录 release tag、center_id、版本、admin token 到期日与交付去向

## 10. 已知限制与残留风险

- CI 构建无法覆盖真实 `/admin/login`、WebSocket 和业务链路；
  交付时必须由部署主机与站点 owner 完成现场验收。
- admin token 默认 90 天到期。重新签发后只需更新外置 `admin.yaml`。
- center zip 与 per-center zip 的文件名不包含站点；下载时按 release tag 和 `center_id` 确认归属。
- 三个工作流均为 `workflow_dispatch`，发布由人工派发；tag 唯一性、站点归属和旧包
  撤销需要发布人按本清单确认。
