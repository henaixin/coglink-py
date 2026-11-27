# Per-center v2 出包 CI/CD（<site>-clients-v<version>-<center_id>）

> 范围：`export-center-bundles.yml` 按具体 center 导出 v2 交付包，并发布到仓库内的
> **私有** GitHub Release。
> 边界：不构建 center 基础包，不修改仓库内容，不向公共渠道上传；`admin` 与
> `client-skill` 只由 Linux job 产出，Windows 只在本机 runner 原生构建 `.exe`。
> `client-mcp` 是绑定 center 地址/CA 的**通用包**，不含固定 `client_token`；
> 每台终端使用管理员签发的一次性登记码初始化。
>
> 命名规范见 `docs/delivery/发布命名规范.md`。

## 1. 输入

工作流只在 `workflow_dispatch` 下运行：

| 输入 | 必填 | 类型 / 默认值 | 说明 |
|---|---|---|---|
| `version` | 是 | string | 交付版本；必须与 `center-info.yaml` 的 `version` 一致。 |
| `center_id` | 是 | string | 26 字符 ULID；必须与 center-info 的 `center_id` 一致。 |
| `site` | 是 | string | 用于 Release 标题与默认 tag 的站点名；不参与包内文件名。 |
| `platforms` | 是 | choice：`all` / `linux` / `windows`，默认 `all` | 选择要构建的平台。 |
| `environment` | 是 | string，默认 `center-delivery` | 保存 `CENTER_INFO_B64` 的 GitHub Environment。 |
| `release_tag` | 否 | string | 留空时默认 `<site>-clients-v<version>-<center_id>`。 |

`site` 是自由文本，但默认 release tag 会直接包含它；其中含空格、`:`、`~` 等
git ref 不允许的字符时，必须显式提供合法的 `release_tag`。`center_id` 会转为大写后
写入产物与报告。Release 标题格式为
`CogLink Clients v<version> — <site> — <center_id>`。

平台矩阵：

| `platforms` | Linux job | Windows job | 产物数 |
|---|---|---|---|
| `all` | 运行 | 运行 | 6 个 zip |
| `linux` | 运行 | 跳过 | 4 个 zip |
| `windows` | 跳过 | 运行 | 2 个 zip |

四个 Linux 产物是 `client-mcp`、`client-skill`、`admin`、`edge`；两个 Windows 产物
是 `client-mcp`、`edge`。只选 `windows` 不会生成 `client-skill` 或 `admin`。
`client-mcp` 两个平台使用相同的一次性登记流程，不再按终端发放固定 token 包。

## 2. GitHub Environment 配置

1. 打开仓库 **Settings → Environments**，创建或选择 `center-delivery`。工作流派发时
   的 `environment` 输入必须与这里完全一致。
2. 在该 Environment 中新增 **Secret**：
   - 名称：`CENTER_INFO_B64`
   - 值：目标 center 的 `center-info.yaml` 全文的 base64 单行内容
3. 可按需配置 Required reviewers、wait timer 或 deployment branch 限制。两个构建
   job 都引用同一 Environment，因此都会受审批策略约束。

本地写入 Environment secret 的示例（不会把内容写到 stdout）：

```bash
umask 077
tmp="$(mktemp)"
base64 -w0 /secure/center-info.yaml > "$tmp"   # macOS: base64 < ... | tr -d '\n'
gh secret set CENTER_INFO_B64 --env center-delivery < "$tmp"
rm -f "$tmp"
```

`CENTER_INFO_B64` 含 URL、CA 与 edge/admin 凭据，可能也保留默认 client 身份字段；
**通用 client-mcp 包不会把 client token 写入包内**。不要粘贴 secret 到工单、聊天、
CI 日志，也不要提交到仓库。工作流只在 job 的临时目录解码一次，文件权限设为
`0600`，且该文件不会被上传到 artifact 或 Release。

## 3. 派发

先确认分支已包含工作流，然后执行：

```bash
gh workflow run export-center-bundles.yml \
  --ref master \
  -f version=1.4.0 \
  -f center_id=01ARZ3NDEKTSV4RRFFQ69G5FAV \
  -f site=site-a \
  -f platforms=all \
  -f environment=center-delivery
```

site-b 可显式传入新规范 tag：

```bash
gh workflow run export-center-bundles.yml \
  --ref master \
  -f version=1.4.0 \
  -f center_id=01M8BRG6CXZ1GEE5CCFVXZQ3V8 \
  -f site=site-b \
  -f platforms=linux \
  -f environment=center-delivery \
  -f release_tag=site-b-clients-v1.4.0-01M8BRG6CXZ1GEE5CCFVXZQ3V8
```

查看运行：

```bash
gh run list --workflow export-center-bundles.yml
gh run watch <run-id>
```

## 4. 工作流结构

1. `linux-export`（`ubuntu-latest`，`platforms != windows`）
   - 校验输入、缺失 secret、解码 center-info。
   - 构建 Linux `coglink-client`，先导出临时 edge 配置，再构建真实 Linux
     `coglink-edge`。
   - 用 `--enrollment-template` 导出通用 `client-mcp`，再导出 `client-skill`、
     `admin`、`edge`。
   - 从 `release.yaml` 取四个组件的子集，调用原版 `tools/verify_v2_packages.py`。
   - 上传四个 zip、Linux `BUILD-REPORT.md`、`SHA256SUMS`。
2. `windows-export`（`windows-2022`，`platforms != linux`）
   - 使用 Git Bash，PySide6 显式保存到 `.venv/Scripts/python.exe`。
   - Windows client/edge 都由 Windows runner 原生构建；edge 使用 `--no-sync`，避免
     `uv run` 重新同步时移除 PySide6。
   - 用 `--enrollment-template` 导出通用 `client-mcp-windows`，再导出
     `edge-windows` 并跑对应子集校验。
   - 上传两个 zip、Windows `BUILD-REPORT.md`、`SHA256SUMS`。
3. `publish`
   - 需要两个 export job；未选中的 job 可以是 `skipped`，但选中的 job 必须成功。
   - 下载全部 artifact，校验预期 zip 恰好齐全，重新生成聚合 `SHA256SUMS` 与
     `BUILD-REPORT.md`。
   - 用 `softprops/action-gh-release` 创建或更新私有 Release；只附加 zip、校验和与
     报告，不写入仓库 contents。

公开仓库会在构建 job 的第一步被拒绝；即使误派发，也不会产出或发布含凭据的包。

## 5. 产物与校验

`platforms=all` 时 Release 含：

```text
CogLink-Client-MCP-<version>-linux-x86_64.zip
CogLink-Client-Skill-<version>.zip
CogLink-Admin-<version>.zip
CogLink-Edge-<version>-linux-x86_64.zip
CogLink-Client-MCP-<version>-windows-x86_64.zip
CogLink-Edge-<version>-windows-x86_64.zip
SHA256SUMS
BUILD-REPORT.md
```

下载并校验聚合清单：

```bash
tag=site-a-clients-v1.4.0-01ARZ3NDEKTSV4RRFFQ69G5FAV
gh release download "$tag" --dir "release-$tag"
(
  cd "release-$tag"
  sha256sum -c SHA256SUMS
)
```

再逐包校验包内清单（以 Linux client MCP 为例）：

```bash
unzip -q "release-$tag/CogLink-Client-MCP-1.4.0-linux-x86_64.zip" \
  -d "release-$tag/unpacked"
(
  cd "release-$tag/unpacked/CogLink-Client-MCP-1.4.0-linux-x86_64"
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

- `CENTER_INFO_B64` 是快照。edge enroll token、admin token、CA、URL 或 center 版本
  任一变化，都必须先在 Environment 更新 secret，再重新派发；不得复用旧 secret。
- 通用 client MCP 包不嵌入固定 client token。轮换某个已登记终端的 token 不需要重发
  client 包；需要重置身份时，由管理员签发新 code，在该终端用 `--force` 重新 `init`。
- URL、CA 或版本变化仍会使旧 client 包失效，必须重新导出两个平台的通用包。
- edge 配置嵌入二进制，任何 URL / 令牌 / CA 变化都必须重新构建 edge。admin 可以现场
  改 `admin.yaml`，但 CI 交付仍应重新导出。通用 client 包的终端专属身份由 `init`
  写入，后续不要用 CI 包覆盖该终端的 `config/client.yaml`。
- 轮换后旧 tag 下的包整体失效。建议发布新的 `release_tag`，并删除或明确标记旧
  Release；不要同时分发新旧两套 per-center 包。
- `center_id` 变化等同新 center，必须使用新 center 的 center-info 和 tag。
- Release 继承仓库可见性；仓库必须保持 private。artifact 默认保留 30 天，Release
  长期保留，权限按仓库成员控制。
- 同一 `release_tag` 重跑会更新同名 assets；发布前先确认 tag 对应关系，避免覆盖仍有
  效的交付。

## 7. 排障

| 现象 | 处理 |
|---|---|
| `CENTER_INFO_B64 missing` | 检查 job 的 `environment` 输入与 Environment secret 名称。 |
| center-info `version` / `center_id` 不一致 | 更新 Environment secret，或修正派发输入；不要绕过校验。 |
| `release_tag is not a valid git tag` | `site` 含空格/特殊字符时显式传合法的 `release_tag`。 |
| Windows 找不到 PySide6 | 检查 `uv sync --frozen --all-extras` 是否成功；工作流会按需安装到 `.venv/Scripts/python.exe`。 |
| `publish` 被跳过 | 至少一个选中的 export job 失败；查看对应 job 日志。 |
| `private repository required` | 该工作流只允许在 private 仓库运行。 |
| 终端 `init` 返回 401 | code 已使用、过期或复制到了第二台终端；重新签发一个 code。 |
| 终端 `init` 返回 400 | client 包与 center 版本不匹配，或包/登记接口不来自同一 center。 |
| `init` 提示已有非占位身份 | 目标 `client.yaml` 已绑定其他终端；确认重置时才加 `--force`。 |

工作流日志与 build report 不打印 center-info、令牌或 CA；如果排障需要检查
center-info，必须在受控终端本地查看，不能贴入 GitHub issue、PR 或聊天。
