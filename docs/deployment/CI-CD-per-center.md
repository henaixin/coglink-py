# Per-center v2 出包 CI/CD

`client.yml`、`edge-linux.yml`、`edge-windows.yml` 与 `release-center.yml` 的 admin 模式分别发布生产环境的下游包。各入口的仓库可见性要求见第 6 节。
`client-mcp` 使用一次性登记码初始化，通用包仅绑定目标 center 的地址和 CA。
Edge 运行配置见[交付与部署手册](交付与部署手册.md#442-edge-单文件的构建与配置)。

## 1. 输入

| 输入 | 必填 | 类型 / 默认值 | 说明 |
|---|---|---|---|
| `version` | 是 | string | 本组件在 `release.yaml` 中的版本 |
| `center_version` | 是 | string | 已部署的 center 版本 |
| `center_id` | 是 | string | 目标站点的 26 字符 ULID |
| `environment` | 是 | string | 存放站点 secrets 的 GitHub Environment，Edge 默认 `site-b`，Client 和 Admin 默认 `center-delivery` |
| `ca_sha256` | 否 | string | 提供 CA 时可用现场 CA 的 SHA-256 指纹核对 Client、Edge 或 Admin 产物。没有 CA 时不能单独提供指纹 |
| `release_tag` | 否 | string | `client-v<version>`、`edge-linux-v<version>`、`edge-windows-v<version>` 或 `center-v<version>-admin-<center_id>` |

## 2. GitHub Environment 配置

1. 打开仓库 **Settings → Environments**，创建或选择 `center-delivery`。工作流派发时
   的 `environment` 输入必须与这里完全一致。若公开站点元数据已保存在
   `center-site-b`（沿用历史命名），派发时显式传入 `environment=center-site-b`。
2. 在该 Environment 中新增 **Secret**：
   - 名称：`CENTER_INFO_PUBLIC_B64`
   - 值：目标 center 的公开 `center-info` 模板（含 URL、CA、center ID 和版本）的 Base64 单行内容
3. 可按需配置 Required reviewers、wait timer 或 deployment branch 限制。读取 secret 的 job 遵循所选 Environment 的审批策略。

本地写入公开模板的示例（不会把内容写到 stdout）：

```bash
umask 077
tmp="$(mktemp)"
base64 -w0 /secure/center-info-public.yaml > "$tmp"   # macOS: base64 < ... | tr -d '\n'
gh secret set CENTER_INFO_PUBLIC_B64 --env center-delivery < "$tmp"
rm -f "$tmp"
```

Client 与独立 Admin 模板使用 `CENTER_INFO_PUBLIC_B64`，该输入不得包含有效令牌。
部署时通过外置 `admin.yaml` 的 `credentials.admin_token` 提供有效管理令牌。
**通用 client-mcp 包不会把 client token 写入包内**。不要粘贴 secret 到工单、聊天、
CI 日志，也不要提交到仓库。工作流在 job 的临时目录解码，该文件不会被上传到
artifact 或 Release。

`CENTER_INFO_B64` 保存含凭据的完整 `center-info.yaml` 快照，用于旧版 Center 站点交付的维护。
现行 `release-center.yml` 的 Center 架构构建从 `CONFIG` 与 `CA_CRT` 生成随包交付的站点模板。
维护仍使用完整快照的站点时，从受控文件更新对应 Environment 中的历史配置：

```bash
# macOS 可用 base64 < /secure/center-info.yaml | tr -d '\n' 生成单行内容
base64 -w0 /secure/center-info.yaml | gh secret set CENTER_INFO_B64 --env center-delivery
```

Edge 工作流从所选 Environment 的 `CONFIG` 读取 `center_id` 与 `server.public_url`，按需从
`CA_CRT` 读取 PEM 证书，并从 `EDGE_ENROLL` 读取有效登记令牌。Actions 生成临时站点元数据，
将完整 Edge 配置编码成 Base64 并编入可执行文件。每个 Edge ZIP 解压后只有一个可执行文件。
冻结版在内存读取配置，现场直接启动或执行 `coglink-edge enroll`。轮换令牌或更换 Center 时重新构建。
正式 Edge 发布只允许在私有仓库运行。Base64 可解码，二进制按含凭据产物交付。

## 3. 派发

工作流进入默认分支后，可分别派发。组件版本取自 `release.yaml`。center 的版本和 ID 取自现场的 `center-info.yaml`。
选择需要发布的工作流。admin 传 `arch=admin`，`version` 使用清单中的 admin 版本。

```bash
CLIENT_VERSION='2.0.0'
EDGE_VERSION='2.0.0'
CENTER_VERSION='2.0.0'
CENTER_ID='01ARZ3NDEKTSV4RRFFQ69G5FAV'
gh workflow run client.yml --ref master -f version="$CLIENT_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment=center-delivery
gh workflow run edge-linux.yml --ref master -f version="$EDGE_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment=site-b
gh workflow run edge-windows.yml --ref master -f version="$EDGE_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment=site-b
gh workflow run release-center.yml --ref master -f arch=admin -f version="$CLIENT_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment=center-delivery \
  -f ca_sha256="$CA_SHA256"
```

提供站点 CA 时，可将 `CA_SHA256` 设为目标 Center 公开 CA 的 SHA-256 指纹。公网受信任证书场景可以省略 `CA_CRT` 和 `CA_SHA256`。

用 `gh run list --workflow <工作流文件名>` 查询运行。
同一 tag 的工作流全程排队执行。构建作业直接将 ZIP 上传到此次运行的 Release 草稿。
发布作业从草稿下载 ZIP，核对资产集合和包内容，上传并复核 `SHA256SUMS` 和 `BUILD-REPORT.md` 后转为正式 Release。

## 4. 构建和发布

- `client.yml` 构建 Linux x86_64 和 Windows x86_64 client MCP，并导出 `client-skill`。
- `edge-linux.yml` 分别构建 Linux x86_64 和 Linux ARM64。ARM64 为无 Qt 版本。
- `edge-windows.yml` 在同一 Windows job 构建 GUI 和 console 版，分别装入两个 ZIP，每个可执行文件内置 PuTTY 和原始许可证。
- `release-center.yml` 的 `arch=admin` 导出带令牌占位符的目标站点模板，发布到独立的 `center-v<version>-admin-<center_id>`。
- Linux 二进制在 manylinux_2_28 容器构建，通过 glibc ABI 门禁并执行 `--version`。Windows 原生构建。
- 发布前按本次组件从 `release.yaml` 选取交付条目，使用 `tools/verify_v2_packages.py` 校验全部 ZIP 和目标 `center_id`。

`export-center-bundles.yml` 自 2026-12-11 起弃用。旧入口仍可手动派发并写入正式 Release，
日常发布请使用上述 v2 工作流。

## 5. 产物与校验

各 tag 聚合对应交付组件的 ZIP、`SHA256SUMS` 和 `BUILD-REPORT.md`。下列文件覆盖四条线：

```text
CogLink-Client-MCP-<version>-linux-x86_64.zip
CogLink-Client-Skill-<version>.zip
CogLink-Admin-<version>.zip
CogLink-Edge-<version>-linux-x86_64.zip
CogLink-Edge-<version>-linux-arm64.zip
CogLink-Client-MCP-<version>-windows-x86_64.zip
CogLink-Edge-<version>-windows-x86_64.zip
CogLink-Edge-<version>-windows-x86_64-console.zip
SHA256SUMS
BUILD-REPORT.md
```

下载并校验聚合清单：

```bash
tag=client-v2.0.0
gh release download "$tag" --dir "release-$tag"
(
  cd "release-$tag"
  sha256sum -c SHA256SUMS
)
```

再逐包校验包内清单（以 Linux client MCP 为例）：

```bash
unzip -q "release-$tag/CogLink-Client-MCP-2.0.0-linux-x86_64.zip" \
  -d "release-$tag/unpacked"
(
  cd "release-$tag/unpacked/CogLink-Client-MCP-2.0.0-linux-x86_64"
  sha256sum -c SHA256SUMS
)
```

Windows 可用 Git Bash 执行同样的 `sha256sum -c`；PowerShell 至少应逐文件比对
`Get-FileHash -Algorithm SHA256`。聚合 `SHA256SUMS` 覆盖全部 zip 与
`BUILD-REPORT.md`；包内 `SHA256SUMS` 覆盖包内文件和 `manifest.json`。

通用 client MCP 包内 `config/client.yaml` 的身份字段是 `__enroll__`，token 为空，
`manifest.json` 写 `secrets.embedded=false` / `secrets.rotation=enrollment`；
包内不得出现固定 `client_id` 或 `client_token`。终端侧安装流程见
`docs/deployment/agent-client-install.md`：

1. 管理员执行 `coglink-center create-client-enrollment --json` 签发 code；
2. 终端解压唯一一份通用包；
3. 执行 `coglink-client init --enrollment-code-file code.txt`，兑换到的身份与 token
   只写入该终端的 `config/client.yaml`（`0600`），code 文件随即删除；
4. 执行 `doctor`、`install-mcp`，重启宿主 Agent。

一个 code 只对应一台终端；code 有 TTL，兑换成功即失效。不要把已初始化的
`client.yaml` 复制给另一台终端。

## 6. 轮换与发布纪律

- Admin 令牌轮换后，更新外置 `admin.yaml` 的 `credentials.admin_token`。
  仅轮换管理令牌时，无需重新出包或重新派发工作流。
- URL、CA 或 center 版本变化时，先更新 `CENTER_INFO_PUBLIC_B64` 中的站点元数据，再按需发布。
- 通用 client MCP 包不嵌入固定 client token。轮换某个已登记终端的 token 不需要重发
  client 包；需要重置身份时，由管理员签发新 code，在该终端用 `--force` 重新 `init`。
- URL、CA 或版本变化仍会使旧 client 包失效，必须重新导出两个平台的通用包。
- 发布新 Edge 包时，更新对应 Environment 中的站点设置。轮换登记令牌后，更新
  `EDGE_ENROLL` 再派发 Edge 工作流。通用 client 包的终端专属身份由 `init` 写入，后续不要用
  CI 包覆盖该终端的 `config/client.yaml`。
- 轮换 Edge 登记令牌后，旧 tag 下的 Edge 包不能用旧令牌登记。建议发布新的
  `release_tag`，并删除或明确标记旧 Release；不要同时分发新旧两套 Edge 包。
- `center_id` 变化等同新 center，必须使用新 center 的 center-info 和 tag。
- Release 继承仓库可见性。`client.yml`、`release-center.yml` 的 Admin 模板发布、`edge-linux.yml` 和 `edge-windows.yml` 均支持 public 或 private，发布不再做可见性检查。私有 Release 的下载权限由仓库访问权限控制。
- CORE-82 已移除旧版 `export-center-bundles.yml` 的 private 门禁。公开 Release 的资产可匿名下载，包内 Edge 登记令牌可从 Base64 还原。旧入口的 `linux` 和 `all` 仅在私有仓库导出 Admin 模板，模板内的管理令牌字段为占位符。详见 [CI/CD 交付手册第 5 节](CI-CD-交付手册.md#5-阶段-c按站点导出下游包)。
- 发布前先确认 tag 对应关系。失败时可在原运行中重跑失败作业，覆盖仅限该运行的草稿资产。
  重新派发请使用新 tag。已发布的 tag 拒绝再次上传。

## 7. 排障

| 现象 | 处理 |
|---|---|
| `CENTER_INFO_PUBLIC_B64 missing` | 检查 job 的 `environment` 输入与 Environment secret 名称。 |
| center-info `version` / `center_id` 不一致 | 更新 Environment secret，或修正派发输入；不要绕过校验。 |
| `release_tag is not a valid git tag` | 检查显式提供的 `release_tag` 是否为合法 Git tag。 |
| Windows 找不到 PySide6 | 检查 `uv sync --frozen --extra edge` 是否成功；工作流会按需安装到 `.venv/Scripts/python.exe`。 |
| `publish` 被跳过 | 该工作流至少一个构建 job 失败；查看对应 job 日志。 |
| 终端 `init` 返回 401 | code 已使用、过期或复制到了第二台终端；重新签发一个 code。 |
| 终端 `init` 返回 400 | client 包与 center 版本不匹配，或包/登记接口不来自同一 center。 |
| `init` 提示已有非占位身份 | 目标 `client.yaml` 已绑定其他终端；确认重置时才加 `--force`。 |

工作流日志与 build report 不打印 center-info、令牌或 CA；如果排障需要检查
center-info，必须在受控终端本地查看，不能贴入 GitHub issue、PR 或聊天。
