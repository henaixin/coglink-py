# Center CI/CD（阶段 1：site-<site>-center-v<version>）

> 范围：只构建并发布 center。client、admin、edge 不在本工作流内；Windows
> client/edge 由阶段 2 提供。

## 触发方式

GitHub → Actions → **Release center** → **Run workflow**。

工作流定义：`.github/workflows/release-center.yml`。
命名规范见 `docs/delivery/发布命名规范.md`。

## 输入

| 输入 | 必填 | 类型 / 默认值 | 说明 |
|---|---|---|---|
| `version` | 是 | string | center 版本，例如 `2.0.0`；同时决定包名与输出目录 `dist/<version>`。 |
| `arch` | 是 | choice：`amd64` / `arm64`，默认 `amd64` | 只构建一个架构；ARM64 在 runner 上通过 QEMU 构建。 |
| `public_url` | 是 | string | 必须是 `https://host[:port]`，不得带路径、查询串、片段或账号信息。写入包内 `center.yaml.example` 的 `server.public_url`。 |
| `center_id` | 是 | string | 与站点配置中的 Center ULID 一致。 |
| `ca_sha256` | 是 | string | 站点 CA 的 SHA-256 指纹，支持带冒号的格式。 |
| `environment` | 否 | string，默认 `site-b` | 保存 `CONFIG` 和 `CA_CRT` 的 GitHub Environment。 |
| `release_tag` | 否 | string | GitHub Release 的 tag。默认 `center-v<version>`，可指定带后缀的 `center-v<version>-<suffix>`。 |

发布前，在所选 GitHub Environment 中配置两个 secrets。`CONFIG` 为 YAML，包含 `center_id`
和 `server.public_url`。`CA_CRT` 为单张公开 CA 的 PEM 文本。构建步骤校验派发的站点 ID、
URL 和 CA 指纹，在临时目录生成发布模板。日志与构建报告省略证书内容和令牌。

## 产物

Release tag：`center-v<version>`，例如 `center-v2.0.0`。

Release 标题：`CogLink Center v<version> — <site> — <platforms>`，其中
`<platforms>` 是聚合后的平台列表，例如 `linux-amd64, linux-arm64`。

Release assets：

```text
CogLink-Center-<version>-linux-<arch>.zip
SHA256SUMS
BUILD-REPORT.md
```

同一 `release_tag` 下，每次运行只上传本次架构的 zip，然后从该 Release 下载当前
全部 `CogLink-Center-*.zip`，重新生成聚合 `SHA256SUMS` 与 `BUILD-REPORT.md`，
并通过 `gh release upload --clobber` 只替换这两个清单文件。因此先跑 amd64、
再跑 arm64（顺序反过来也可以）后，最终清单覆盖两个 zip；只跑一个架构时也仍然
生成可用的单包清单。聚合清单按文件名排序，报告包含版本、release tag、public URL、
commit、全部 platform 以及每个 zip 的 SHA-256，不包含 CA 或 token 内容。

zip 内另有 center 包自己的 `manifest.json` 和 `SHA256SUMS`，并保持
`package-contract-v2.md` §3.1 的精确文件树：

```text
CogLink-Center-<version>-linux-<arch>/
├── center.yaml.example
├── certs/
│   ├── coglink-center-ca.crt
│   └── center-info.yaml (站点正式包)
├── compose.yaml
├── images/
│   └── coglink-center-<version>-linux-<arch>.tar
├── install.sh
├── manifest.json
├── SHA256SUMS
└── uninstall.sh
```

解压后执行 `install.sh` 会创建 `data/`，顶层共 9 项。运行态配置位于 `data/center.yaml`，
宿主机端口覆盖文件也写入 `data/`。

工作流发布前会调用 `tools/verify_v2_packages.py`，校验 zip 内的 manifest schema、
文件白名单、权限、manifest 哈希与 `SHA256SUMS`。

## 下载与校验

Release 位于当前 GitHub 仓库内；仓库为 private 时，Release 也仅对授权成员可见。
先完成 `gh auth login`，再执行：

```bash
tag=center-v2.0.0
release_dir="release-$tag"
mkdir -p "$release_dir"
gh release download "$tag" --dir "$release_dir" \
  --pattern 'CogLink-Center-*.zip' \
  --pattern 'SHA256SUMS' \
  --pattern 'BUILD-REPORT.md'
(
  cd "$release_dir"
  sha256sum -c SHA256SUMS
)
```

聚合清单可能同时列出 amd64 与 arm64，因此校验前必须下载清单中列出的全部 zip；
只下载单个架构时 `sha256sum -c SHA256SUMS` 会报告缺少文件。随后可按架构逐包校验
包内清单：

```bash
unzip -q "$release_dir/CogLink-Center-2.0.0-linux-amd64.zip" \
  -d "$release_dir/unpacked-amd64"
(
  cd "$release_dir/unpacked-amd64/CogLink-Center-2.0.0-linux-amd64"
  sha256sum -c SHA256SUMS
)
```

ARM64 只需把上面的 `amd64` 换成 `arm64`。解压后的包按 center 交付手册安装。

## 阶段边界

- 阶段 1 只发布 center；工作流不构建 client、admin 或 edge。
- Windows client/edge 的构建、签名/打包与发布放到阶段 2。
- 同一 `release_tag` 可补充另一个架构。已存在的同名 ZIP 保留，发布后重算聚合清单。
- 测试/预发布包使用 `test-v<version>-<arch>`（例如 `test-v2.0.0-amd64`），标题为
  `CogLink Test Center v<version> — linux-<arch>`，不得当作站点正式 Release。
