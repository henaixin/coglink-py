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
| `public_url` | 是 | string | 必须是 `https://host[:port]`，不得带路径、查询串、片段或账号信息。仅用于构建校验，真实值记录在 `BUILD-REPORT.md`。Center ZIP 的地址约定见[交付与部署手册 §6.1](交付与部署手册.md#61-包与解压布局)。 |
| `environment` | 否 | string，默认 `site-b` | GitHub Environment，用于站点发布审批。 |
| `release_tag` | 否 | string | GitHub Release 的 tag。默认 `center-v<version>`，可指定带后缀的 `center-v<version>-<suffix>`。 |

`center_id`、`CA_CRT` 和 `ca_sha256` 用于同一工作流的 `arch=admin` 分支。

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
生成可用的单包清单。第二个架构上传并通过校验后，工作流正式发布 Release。聚合清单按文件名排序，报告包含版本、release tag、public URL、
commit、全部 platform 以及每个 zip 的 SHA-256，不包含 CA 或 token 内容。

### Center 2.3.3 发布示例

发布前先确认 `release.yaml` 的顶层 `version`、`center-amd64.version` 与
`center-arm64.version` 都是 `2.3.3`。client 和 edge 的版本项按各自的发布范围保留，admin 与 Center 共享版本组，
版本清单以 `release.yaml` 为准。

两个架构使用 `site-b` Environment 和同一个 `center-v2.3.3` tag，分别派发一次：

```bash
PUBLIC_URL='https://<生产环境主机>:<端口>'

gh workflow run release-center.yml --ref master \
  -f version=2.3.3 \
  -f arch=amd64 \
  -f public_url="$PUBLIC_URL" \
  -f environment=site-b \
  -f release_tag=center-v2.3.3

gh workflow run release-center.yml --ref master \
  -f version=2.3.3 \
  -f arch=arm64 \
  -f public_url="$PUBLIC_URL" \
  -f environment=site-b \
  -f release_tag=center-v2.3.3
```

先完成 amd64 或 arm64 均可。第二次运行会将另一套 ZIP 合并到同一个 Release，
最终 `center-v2.3.3` 必须同时包含 amd64 与 arm64 资产后再进入部署验收。

zip 内另有 center 包自己的 `manifest.json` 和 `SHA256SUMS`，并保持
`package-contract-v2.md` §3.1 的精确文件树：

```text
CogLink-Center-<version>-linux-<arch>/
├── center.yaml.example
├── compose.yaml
├── data/ (空目录)
├── images/
│   └── coglink-center-<version>-linux-<arch>.tar
├── install.sh
├── manifest.json
├── SHA256SUMS
└── uninstall.sh
```

解压和安装后的顶层均为上述 8 项。ZIP 含空的 `data/`，安装后实例配置、会话签名密钥和端口覆盖文件写入该目录。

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
