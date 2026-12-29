# Per-center v2 出包 CI/CD

`client.yml`、`edge-linux.yml`、`edge-windows.yml` 与 `release-center.yml` 的 admin 模式分别发布生产环境的下游包。各入口的仓库可见性要求见第 6 节。
`client-mcp` 使用一次性登记码初始化，部署时填写地址。只有提供站点 CA 时，包内配置才包含 `center.ca_pem`。
Edge 运行配置见[交付与部署手册](交付与部署手册.md#442-edge-单文件的构建与配置)。

## 1. 输入

| 输入 | 必填 | 类型 / 默认值 | 说明 |
|---|---|---|---|
| `version` | 是 | string | 本组件在 `release.yaml` 中的版本 |
| `center_version` | Edge 必填 | string | 已部署的 Center 版本 |
| `center_id` | Client 和 Edge 必填 | string | 目标站点的 26 字符 ULID。Admin 默认从 `CONFIG.center_id` 读取 |
| `environment` | 是 | string | 选择目标站点的 GitHub Environment，默认 `site-b` |
| `ca_sha256` | 否 | string | 提供 CA 时可用现场 CA 的 SHA-256 指纹核对 Client、Edge 或 Admin 产物。没有 CA 时不能单独提供指纹 |
| `release_tag` | 否 | string | 默认 `client-v<version>-<environment>`、`edge-linux-v<version>-<environment>`、`edge-windows-v<version>-<environment>` 或 `center-v<version>-admin-<center_id>-<environment>` |

Release 标题使用所选环境名和中心 ID。选择 `site-c` 并留空 `release_tag` 时，Client 2.3.0 使用
`client-v2.3.0-site-c`。手填完整 tag 可覆盖默认值，例如 `client-v2.3.0-site-c-r2`。
环境名含空格时需要手填合法 tag。若手填的 tag 与其他站点的草稿冲突，请换用独立 tag。

## 2. GitHub Environment 配置

在仓库 **Settings → Environments** 选择目标站点。派发时将 `environment` 设为该环境名。

- 公网证书由终端默认信任时，省略 `CA_CRT` 和 `ca_sha256`。生成的配置保留 `tls_verify: true`。
- 自定义信任时，环境 Secret `CA_CRT` 填写一张完整的 PEM 证书。可用 `ca_sha256` 核对其 DER 指纹。
- Admin 和 Edge 需要 `CONFIG.center_id`，Edge 另需 `CONFIG.server.public_url` 和 `EDGE_ENROLL`。
  部署时通过外置 `admin.yaml` 的 `credentials.admin_token` 提供有效管理令牌。

`CENTER_INFO_B64` 保存含凭据的完整 `center-info.yaml` 快照，用于旧版 Center 站点交付的维护。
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
SITE='site-b'  # 替换为目标站点的 Environment
gh workflow run client.yml --ref master -f version="$CLIENT_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment="$SITE"
gh workflow run edge-linux.yml --ref master -f version="$EDGE_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment="$SITE"
gh workflow run edge-windows.yml --ref master -f version="$EDGE_VERSION" \
  -f center_version="$CENTER_VERSION" -f center_id="$CENTER_ID" -f environment="$SITE"
gh workflow run release-center.yml --ref master -f arch=admin -f version="$CENTER_VERSION" \
  -f center_id="$CENTER_ID" -f environment="$SITE"
```

需要校验证书指纹时，在对应的派发命令中追加 `-f ca_sha256="$CA_SHA256"`。

用 `gh run list --workflow <工作流文件名>` 查询运行。
Client 和 Edge 按最终 tag 排队执行。Admin 的中心 ID 可由站点配置提供，因此同版本 Admin 派发统一排队。
构建作业直接将 ZIP 上传到此次运行的 Release 草稿。
发布作业从草稿下载 ZIP，核对资产集合和包内容，上传并复核 `SHA256SUMS` 和 `BUILD-REPORT.md` 后转为正式 Release。

## 4. 构建和发布

- `client.yml` 构建 Linux x86_64 和 Windows x86_64 client MCP，并导出 `client-skill`。
- `edge-linux.yml` 分别构建 Linux x86_64 和 Linux ARM64。ARM64 为无 Qt 版本。
- `edge-windows.yml` 在同一 Windows job 构建 GUI 和 console 版，分别装入两个 ZIP，每个可执行文件内置 PuTTY 和原始许可证。
- `release-center.yml` 的 `arch=admin` 导出带令牌占位符的目标站点模板，发布到独立的 `center-v<version>-admin-<center_id>-<environment>`。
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
tag=client-v2.0.0-site-b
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
- 站点地址变更时更新 `CONFIG.server.public_url` 和终端地址。自定义 CA 轮换时更新 `CA_CRT` 及已使用的指纹。
- 通用 client MCP 包不嵌入固定 client token。轮换某个已登记终端的 token 不需要重发
  client 包；需要重置身份时，由管理员签发新 code，在该终端用 `--force` 重新 `init`。
- 公网证书正常续期且新链仍受默认信任时可继续使用原包。切换信任模式时同步检查旧终端配置中的 `center.ca_pem`。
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
| 缺少 CA 证书，无法核对 `ca_sha256` | 核对所选环境的 `CA_CRT`。使用默认信任时清空指纹输入。 |
| center-info `version` / `center_id` 不一致 | 更新 Environment secret，或修正派发输入；不要绕过校验。 |
| `release_tag is not a valid git tag` | 检查显式提供的 `release_tag` 是否为合法 Git tag。 |
| Windows 找不到 PySide6 | 检查 `uv sync --frozen --extra edge` 是否成功；工作流会按需安装到 `.venv/Scripts/python.exe`。 |
| `publish` 被跳过 | 该工作流至少一个构建 job 失败；查看对应 job 日志。 |
| 终端 `init` 返回 401 | code 已使用、过期或复制到了第二台终端；重新签发一个 code。 |
| 终端 `init` 返回 400 | client 包与 center 版本不匹配，或包/登记接口不来自同一 center。 |
| `init` 提示已有非占位身份 | 目标 `client.yaml` 已绑定其他终端；确认重置时才加 `--force`。 |

工作流日志与 build report 不打印 center-info、令牌或 CA；如果排障需要检查
center-info，必须在受控终端本地查看，不能贴入 GitHub issue、PR 或聊天。
