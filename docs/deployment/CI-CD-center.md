# Center CI/CD（site-b-center-v<version>）

> `release-center.yml` 发布 center 基础包，并在 amd64 派发时一并发布 admin skill。

## 触发方式

GitHub → Actions → **Release center** → **Run workflow**。

工作流定义：`.github/workflows/release-center.yml`。
命名规范见 `docs/delivery/发布命名规范.md`。

## 输入

| 输入 | 必填 | 类型 / 默认值 | 说明 |
|---|---|---|---|
| `version` | 是 | string | center 版本，例如 `1.4.0`；同时决定包名与输出目录 `dist/<version>`。 |
| `arch` | 是 | choice：`amd64` / `arm64`，默认 `amd64` | 只构建一个架构；ARM64 在 runner 上通过 QEMU 构建。 |
| `public_url` | 是 | string | 必须是 `https://host[:port]`，不得带路径、查询串、片段或账号信息。写入包内 `center.yaml.example` 的 `server.public_url`。 |
| `ca_cert_b64` | 否 | string | base64 编码的 PEM 证书。提供时替换仓库默认 CA；不提供时使用 `ops/packaging/certs/coglink-center-ca.crt`。 |
| `release_tag` | 否 | string | GitHub Release 的 tag。新发版必须显式传入 `site-b-center-v<version>`，例如 `site-b-center-v1.4.0`；不要使用不带站点和类型的裸版本 tag。 |

`ca_cert_b64` 生成示例（只在本地执行，不要把中间文件提交到仓库）：

```bash
# macOS
base64 < ops/packaging/certs/coglink-center-ca.crt | tr -d '\n' | pbcopy

# Linux（Wayland）
base64 -w0 ops/packaging/certs/coglink-center-ca.crt | wl-copy
```

工作流只在 temp 目录解码该值，权限设为 `0600`；日志和 `BUILD-REPORT.md` 不打印 CA
内容。center 基础包本身不含 token。

amd64 派发前，在私有仓库的 `center-delivery` Environment 写入 `CENTER_INFO_B64`，
其版本和公网地址须匹配本次派发。已有目标 center 时可先跑 amd64、再跑 arm64。
全新站点可先跑 arm64，在匹配的主机上部署并生成 center-info，再配置 secret 和派发 amd64。

## 产物

Release tag：`site-b-center-v<version>`，例如 `site-b-center-v1.4.0`。

Release 标题：`CogLink Center v<version> — <site> — <platforms>`，其中
`<platforms>` 是聚合后的平台列表，例如 `linux-amd64, linux-arm64`。

Release assets：

```text
CogLink-Center-<version>-linux-<arch>.zip
CogLink-Admin-<version>.zip
SHA256SUMS
BUILD-REPORT.md
```

同一 `release_tag` 下，amd64 派发同时上传 admin ZIP，arm64 派发只上传对应的 center ZIP。
每次都会下载当前全部 `CogLink-Center-*.zip` 和 `CogLink-Admin-*.zip`，重算聚合
`SHA256SUMS` 与 `BUILD-REPORT.md`，并通过 `gh release upload --clobber` 更新清单。
聚合报告含版本、公网地址、构建提交、平台和每个 ZIP 的 SHA-256。

zip 内另有 center 包自己的 `manifest.json` 和 `SHA256SUMS`，并保持
`package-contract-v2.md` §3.1 的精确文件树：

```text
CogLink-Center-<version>-linux-<arch>/
├── images/coglink-center-<version>-linux-<arch>.tar
├── compose.yaml
├── install.sh
├── uninstall.sh
├── gen-secrets.sh
├── gen-center-info.sh
├── center.yaml.example
├── certs/coglink-center-ca.crt
├── manifest.json
└── SHA256SUMS
```

工作流发布前会调用 `tools/verify_v2_packages.py`，校验 zip 内的 manifest schema、
文件白名单、权限、manifest 哈希与 `SHA256SUMS`。

## 下载与校验

Release 位于当前 GitHub 仓库内；仓库为 private 时，Release 也仅对授权成员可见。
先完成 `gh auth login`，再执行：

```bash
tag=site-b-center-v1.4.0
release_dir="release-$tag"
mkdir -p "$release_dir"
gh release download "$tag" --dir "$release_dir" \
  --pattern 'CogLink-Center-*.zip' \
  --pattern 'CogLink-Admin-*.zip' \
  --pattern 'SHA256SUMS' \
  --pattern 'BUILD-REPORT.md'
(
  cd "$release_dir"
  sha256sum -c SHA256SUMS
)
```

聚合清单可能同时列出 amd64、arm64 与 admin，因此校验前必须下载清单中列出的全部 ZIP。
只下载单个架构时 `sha256sum -c SHA256SUMS` 会报告缺少文件。随后可按架构逐包校验
包内清单：

```bash
unzip -q "$release_dir/CogLink-Center-1.4.0-linux-amd64.zip" \
  -d "$release_dir/unpacked-amd64"
(
  cd "$release_dir/unpacked-amd64/CogLink-Center-1.4.0-linux-amd64"
  sha256sum -c SHA256SUMS
)
```

ARM64 只需把上面的 `amd64` 换成 `arm64`。解压后的包按 center 交付手册安装。

## 阶段边界

- admin 包含部署凭据，仅随私有 center Release 交付。client 与 edge 各自发布。
- Windows client/edge 的构建、签名/打包与发布放到阶段 2。
- 同一 `release_tag` 重跑会替换同名架构 zip，并重算两个聚合清单；不会删除或替换
  其它架构 zip 或其它 assets。发布前仍应先确认版本与 tag。
- 测试/预发布包使用 `test-v<version>-<arch>`（例如 `test-v1.4.0-amd64`），标题为
  `CogLink Test Center v<version> — linux-<arch>`，不得当作站点正式 Release。
