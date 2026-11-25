# Center CI/CD（阶段 1）

> 范围：只构建并发布 center。client、admin、edge 不在本工作流内；Windows
> client/edge 由阶段 2 提供。

## 触发方式

GitHub → Actions → **Release center** → **Run workflow**。

工作流定义：`.github/workflows/release-center.yml`。

## 输入

| 输入 | 必填 | 类型 / 默认值 | 说明 |
|---|---|---|---|
| `version` | 是 | string | center 版本，例如 `1.4.0`；同时决定包名与输出目录 `dist/<version>`。 |
| `arch` | 是 | choice：`amd64` / `arm64`，默认 `amd64` | 只构建一个架构；ARM64 在 runner 上通过 QEMU 构建。 |
| `public_url` | 是 | string | 必须是 `https://host[:port]`，不得带路径、查询串、片段或账号信息。写入包内 `center.yaml.example` 的 `server.public_url`。 |
| `ca_cert_b64` | 否 | string | base64 编码的 PEM 证书。提供时替换仓库默认 CA；不提供时使用 `ops/packaging/certs/coglink-center-ca.crt`。 |
| `release_tag` | 否 | string，默认 `v<version>` | GitHub Release 的 tag。留空时使用 `v` 加 `version`。 |

`ca_cert_b64` 生成示例（只在本地执行，不要把中间文件提交到仓库）：

```bash
# macOS
base64 < ops/packaging/certs/coglink-center-ca.crt | tr -d '\n' | pbcopy

# Linux（Wayland）
base64 -w0 ops/packaging/certs/coglink-center-ca.crt | wl-copy
```

工作流只在 temp 目录解码该值，权限设为 `0600`；日志和 `BUILD-REPORT.md` 不打印 CA
内容。center 包本身不含 token，工作流也不使用 Docker secrets。

## 产物

Release tag：`<release_tag>`（默认 `v<version>`）。

Release assets：

```text
CogLink-Center-<version>-linux-<arch>.zip
SHA256SUMS
BUILD-REPORT.md
```

`SHA256SUMS` 覆盖 zip 与 `BUILD-REPORT.md`。zip 内另有 center 包自己的
`manifest.json` 和 `SHA256SUMS`，并保持 `package-contract-v2.md` §3.1 的精确文件树：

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
gh release download v1.4.0 \
  --pattern 'CogLink-Center-1.4.0-linux-amd64.zip' \
  --pattern 'SHA256SUMS' \
  --pattern 'BUILD-REPORT.md'
sha256sum -c SHA256SUMS
```

ARM64 只需把下载模式中的 `amd64` 换成 `arm64`。解压后的包按 center 交付手册安装。

## 阶段边界

- 阶段 1 只发布 center；工作流不构建 client、admin 或 edge。
- Windows client/edge 的构建、签名/打包与发布放到阶段 2。
- 同一 `release_tag` 重跑会更新该 Release 的对应 assets；发布前应先确认版本与 tag。
