# CogLink 发版流程

本文整理当前 GitHub Actions v2 发版流程，覆盖 Center、Admin、Client、Edge Linux 和 Edge Windows。

所有正式发版都应从最新的 `master` 触发。发版前先确认代码、版本清单和 GitHub Environment 已准备完成。

## 1. 发版前准备

### 1.1 同步本地项目

在项目物理路径执行：

```bash
cd ~/env/DevForge/products/coglink-py

git fetch origin master
git switch master
git reset --hard origin/master
git status --short
git rev-parse HEAD
git rev-parse origin/master
```

预期结果：

- 当前分支是 `master`
- `HEAD` 与 `origin/master` 的 SHA 一致
- `git status --short` 没有输出

不要在未备份本地修改的情况下执行 `git reset --hard`。

### 1.2 检查版本清单

版本来源是根目录的 `release.yaml`。

当前项目的版本关系如下：

| 组件 | 版本关系 |
|---|---|
| Center amd64 | 跟随 Center 版本 |
| Center arm64 | 跟随 Center 版本 |
| Admin | 跟随 Center 版本 |
| Client MCP | 使用 Client 版本 |
| Client Skill | 跟随 Client 版本 |
| Edge Linux | 使用 Edge 版本 |
| Edge Windows | 使用 Edge 版本 |

查看版本：

```bash
sed -n '1,90p' release.yaml
```

本次项目的目标版本口径是：

- Center：`2.3.3`
- Admin：`2.3.3`
- Client：`2.3.0`
- Edge：`2.3.0`

### 1.3 检查 GitHub Environment

默认站点环境是 `site-b`。

查看 Environment 中的 Secret 名称：

```bash
gh secret list --repo henaixin/coglink-py --env site-b
```

当前流程使用的环境变量：

| Secret | Center | Admin | Client | Edge |
|---|---:|---:|---:|---:|
| `CONFIG` | 不读取 | 用于自动解析 `center_id` | 不读取 | 必需 |
| `CA_CRT` | 不读取 | 用于自动计算 `ca_sha256` | 必需 | 必需 |
| `EDGE_ENROLL` | 不使用 | 不使用 | 不使用 | 必需 |

不要在聊天、Issue、PR、日志或命令输出中打印 Secret 内容。

## 2. Center 发版

Center 使用：

```text
.github/workflows/release-center.yml
```

Center 发版只构建一个架构。amd64 和 arm64 需要分别触发。

Center 的默认基础镜像是：

```text
python:3.12-slim
```

默认包内地址是：

```text
https://127.0.0.1:8080
```

该地址用于 Center 包内的本地监听配置。正式部署时由部署配置提供实际访问地址。

### 2.1 Center amd64

```bash
gh workflow run release-center.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.3 \
  -f arch=amd64 \
  -f environment=site-b
```

### 2.2 Center arm64

```bash
gh workflow run release-center.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.3 \
  -f arch=arm64 \
  -f environment=site-b
```

### 2.3 Center 可选参数

通常只需要传入 `version`、`arch` 和 `environment`。

可选参数：

| 参数 | 默认值 | 用途 |
|---|---|---|
| `public_url` | `https://127.0.0.1:8080` | 覆盖包内 Center 地址 |
| `base_image` | `python:3.12-slim` | 临时覆盖 Docker 基础镜像 |
| `release_tag` | `center-v<version>` | 重复发版时追加后缀 |
| `validate_template_only` | `false` | 只做输入和 CA 检查，不发布 |

示例，使用自定义镜像：

```bash
gh workflow run release-center.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.3 \
  -f arch=amd64 \
  -f environment=site-b \
  -f base_image=python:3.12-slim
```

### 2.4 Center 产物

默认产物：

```text
CogLink-Center-<version>-linux-amd64.zip
CogLink-Center-<version>-linux-arm64.zip
```

默认 Tag：

```text
center-v<version>
```

amd64 和 arm64 使用相同的默认 Tag。两个架构都上传并校验成功后，workflow 才会将 Release 从 draft 发布为正式 Release。

## 3. Admin 发版

Admin 通过同一个 Center workflow 发版：

```text
.github/workflows/release-center.yml
```

Admin 跟随 Center 版本。Admin 不需要真实 `public_url`。

### 3.1 Admin 发版命令

PR #130 合并后，`prepare-admin` 会绑定 `inputs.environment || site-b`，并从 Environment 自动读取站点 Secret。

```bash
gh workflow run release-center.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.3 \
  -f arch=admin \
  -f environment=site-b
```

### 3.2 Admin 参数派生

Admin workflow 会在 runner 内部完成：

1. 从 `CONFIG.center_id` 解析 `center_id`
2. 从 `CA_CRT` 的 DER 编码计算 SHA-256
3. 校验手动输入的 `center_id` 或 `ca_sha256`，如有输入则必须与 Secret 派生值一致
4. 使用派生值校验和导出 Admin ZIP

通常不需要手动传入：

- `center_id`
- `ca_sha256`
- `public_url`
- `base_image`

### 3.3 Admin 产物

默认产物：

```text
CogLink-Admin-<version>.zip
```

默认 Tag：

```text
center-v<version>-admin-<center_id>
```

Admin ZIP 中包含：

```text
admin.yaml
manifest.json
SHA256SUMS
skills/coglink-admin/...
```

包内的管理令牌是全零占位符。部署时应复制包内 `admin.yaml` 到外部配置路径，并填入实际 Admin 令牌。

## 4. Client 发版

Client 使用：

```text
.github/workflows/client.yml
```

Client workflow 当前要求显式传入：

- `version`
- `center_version`
- `center_id`
- `environment`

### 4.1 Client 发版命令

```bash
gh workflow run client.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.0 \
  -f center_version=2.3.3 \
  -f center_id=<CENTER_ID> \
  -f environment=site-b
```

如果项目的 Client Environment 使用其他名称，将 `site-b` 替换为实际 Environment。

### 4.2 Client 可选参数

| 参数 | 用途 |
|---|---|
| `ca_sha256` | 校验目标站点 CA 指纹 |
| `release_tag` | 重复发布时追加后缀 |

示例：

```bash
gh workflow run client.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.0 \
  -f center_version=2.3.3 \
  -f center_id=<CENTER_ID> \
  -f environment=site-b \
  -f ca_sha256=<CA_SHA256>
```

### 4.3 Client 产物

```text
CogLink-Client-MCP-<version>-linux-x86_64.zip
CogLink-Client-MCP-<version>-windows-x86_64.zip
CogLink-Client-Skill-<version>.zip
```

默认 Tag：

```text
client-v<version>
```

## 5. Edge Linux 发版

Edge Linux 使用：

```text
.github/workflows/edge-linux.yml
```

### 5.1 Edge Linux 发版命令

```bash
gh workflow run edge-linux.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.0 \
  -f center_version=2.3.3 \
  -f center_id=<CENTER_ID> \
  -f environment=site-b
```

Edge Linux 的 Environment 必须提供：

- `CONFIG`
- `CA_CRT`
- `EDGE_ENROLL`

可选参数：

- `ca_sha256`
- `release_tag`

示例：

```bash
gh workflow run edge-linux.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.0 \
  -f center_version=2.3.3 \
  -f center_id=<CENTER_ID> \
  -f environment=site-b \
  -f ca_sha256=<CA_SHA256>
```

### 5.2 Edge Linux 产物

```text
CogLink-Edge-<version>-linux-x86_64.zip
CogLink-Edge-<version>-linux-arm64.zip
```

默认 Tag：

```text
edge-linux-v<version>
```

每个 ZIP 只包含一个 Edge 可执行文件。登记配置和登记令牌在构建时写入可执行文件，发布后不要把 Secret 写入 ZIP 外的日志或文档。

## 6. Edge Windows 发版

Edge Windows 使用：

```text
.github/workflows/edge-windows.yml
```

### 6.1 Edge Windows 发版命令

```bash
gh workflow run edge-windows.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.0 \
  -f center_version=2.3.3 \
  -f center_id=<CENTER_ID> \
  -f environment=site-b
```

可选参数：

- `ca_sha256`
- `release_tag`

### 6.2 Edge Windows 产物

```text
CogLink-Edge-<version>-windows-x86_64.zip
CogLink-Edge-<version>-windows-x86_64-console.zip
```

默认 Tag：

```text
edge-windows-v<version>
```

## 7. 查询运行状态

列出指定 workflow 的最近运行：

```bash
gh run list \
  --repo henaixin/coglink-py \
  --workflow release-center.yml \
  --branch master \
  --limit 10
```

查看单次运行：

```bash
gh run view <RUN_ID> \
  --repo henaixin/coglink-py
```

查看失败日志：

```bash
gh run view <RUN_ID> \
  --repo henaixin/coglink-py \
  --log-failed
```

发版任务完成后，最终状态应为：

```text
status: completed
conclusion: success
```

## 8. 发版后校验

### 8.1 查看 Release

```bash
gh release view <TAG> --repo henaixin/coglink-py
```

### 8.2 下载并校验 SHA256

```bash
TAG='center-v2.3.3'
mkdir -p "release-$TAG"
gh release download "$TAG" \
  --repo henaixin/coglink-py \
  --dir "release-$TAG"

(
  cd "release-$TAG"
  sha256sum -c SHA256SUMS
)
```

Admin 示例：

```bash
TAG='center-v2.3.3-admin-<CENTER_ID>'
mkdir -p "release-$TAG"
gh release download "$TAG" \
  --repo henaixin/coglink-py \
  --dir "release-$TAG"

(
  cd "release-$TAG"
  sha256sum -c SHA256SUMS
)
```

### 8.3 验证交付包

使用仓库自带校验器：

```bash
uv run --frozen python tools/verify_v2_packages.py \
  --packages "$PACKAGES_DIR" \
  --expect-center-id "$CENTER_ID" \
  --expect-ca-sha256 "$CA_SHA256"
```

Center 基础包不绑定 `center_id`。校验 Center 包时使用：

```bash
uv run --frozen python tools/verify_v2_packages.py \
  --component center \
  --packages "$PACKAGES_DIR"
```

## 9. 发版失败处理

### 9.1 输入校验失败

优先检查：

- `version` 是否与 `release.yaml` 中对应组件一致
- `center_version` 是否为已部署 Center 版本
- `center_id` 是否是 26 字符 ULID
- `environment` 是否存在且名称完全匹配
- Environment 是否配置所需 Secret

### 9.2 CA 指纹不匹配

重新从受控 CA 文件计算指纹，不要从聊天或日志复制：

```bash
openssl x509 -in /secure/coglink-center-ca.crt -outform DER \
  | sha256sum
```

然后把结果中的十六进制摘要作为 `ca_sha256` 传入。

### 9.3 草稿 Release 已存在

同一个 Tag 的草稿 Release 可能阻止新的发布。先查看：

```bash
gh release view <TAG> --repo henaixin/coglink-py
```

如果确认是失败运行遗留的草稿，再删除草稿并重新触发：

```bash
gh release delete <TAG> \
  --repo henaixin/coglink-py \
  --yes
```

不要删除已经正式发布的 Release。

### 9.4 Admin 找不到 CONFIG 或 CA_CRT

确认：

1. 发版 job 使用了 `environment: site-b`
2. `site-b` 中存在 `CONFIG` 和 `CA_CRT`
3. PR #129 和 PR #130 已经合并到当前 `master`
4. workflow run 的 `headSha` 是最新 `master`

### 9.5 重新触发

修复后使用新的 Tag 后缀，避免复用已发布 Tag：

```bash
gh workflow run release-center.yml \
  --repo henaixin/coglink-py \
  --ref master \
  -f version=2.3.3 \
  -f arch=admin \
  -f environment=site-b \
  -f release_tag=center-v2.3.3-admin-<CENTER_ID>-retry1
```

## 10. 推荐的完整顺序

Center 和 Admin 的推荐顺序：

1. 同步本地 `master`
2. 确认 `master` 已包含最新 PR
3. 触发 Center amd64
4. 等待并确认成功
5. 触发 Center arm64
6. 等待并确认成功
7. 触发 Admin
8. 等待并确认成功
9. 下载 Release 并校验 `SHA256SUMS`
10. 用 `tools/verify_v2_packages.py` 做最终包校验

Client 和 Edge 的推荐顺序：

1. 确认目标 Center 已部署并记录 `center_version`
2. 确认 `center_id` 和 Environment
3. 先发 Client
4. 再发 Edge Linux
5. 再发 Edge Windows
6. 下载并校验各自 Release
7. 在目标机器执行版本和连通性验证

## 11. 相关文件

- `.github/workflows/release-center.yml`
- `.github/workflows/client.yml`
- `.github/workflows/edge-linux.yml`
- `.github/workflows/edge-windows.yml`
- `release.yaml`
- `tools/verify_v2_packages.py`
- `docs/delivery/发布命名规范.md`
- `docs/deployment/CI-CD-per-center.md`

