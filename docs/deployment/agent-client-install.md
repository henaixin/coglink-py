# CogLink 1.4.2 Agent 客户端安装（AGENT-INSTALL）

本文件给“自己安装”的宿主 Agent 使用。**读者：安装 Agent，不是最终用户。**
用户侧的架构与快速使用见 `client-使用说明.md`；登记码签发/使用见
`client-登记码-使用教程.md`。

默认最小模式（当前）：

- CogLink-Client-MCP-1.4.2-<platform>.zip
- CogLink-Client-Skill-1.4.2.zip
- 本文 agent-client-install.md
- 发送方在消息中给出 expected site / center_id / version（不含 token/code）
- 一次性登记 code 单独安全传递

不要求 KIT-INFO.txt 或 KIT-SHA256SUMS。kit 是可选的发送方防错层，见
agent-kit.md；只有发送方明确提供了 kit 文件时，才执行第 2 节的 KIT 校验。

没有 KIT 文件时：

- 跳过第 2 节的 KIT 校验，按第 3 节解压并校验包内清单；
- 在第 4 节 init 之前，用发送方消息里的 center_id、version 与两个包内
  manifest.json 对照；不一致就停止。

发送方仍可用 tools/make_client_kit.py 生成可选 kit。

## 1. 开工前检查

任一条件不满足就停止并报告，不要猜、不要改造安装方式：

- 已确认主机 OS/arch；包平台必须匹配主机。按发送方提供的资产选择 `linux-x86_64`、
  `windows-x86_64` 或 `macos-arm64`。`macos-arm64` 需要 Apple Silicon 和 macOS 13.0 或更新版本。
- 已确认可用的解压命令：Linux/macOS 用 `unzip`，Windows PowerShell 用
  `Expand-Archive`。
- 已选定固定安装目录，且该目录尚不存在或为空；不要把新版本混进旧版本目录。
- 有权限修改宿主 MCP 配置，并有权限重启或重载宿主。
- 已通过独立渠道收到一次性登记码；一个 code 只给一台终端。

安装后也不得把 `client.yaml` 复制到另一台终端。它包含本终端身份和令牌。

以下命令假定在同一 shell 会话中按顺序执行；变量会供后续步骤复用。若必须分段执行，
先重新设置前面用到的变量。

Linux / macOS 在下载目录定义后续校验使用的函数。

```bash
die() { echo "$1" >&2; exit 1; }
check_sums() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "$1"
  else
    shasum -a 256 -c "$1"
  fi
}
```

## 2. 校验发送方清单

### Linux / macOS

```bash
KIT_DIR="$PWD"
cd "$KIT_DIR" && check_sums KIT-SHA256SUMS
```

`KIT-SHA256SUMS` 只列本次发送的 MCP/Skill 两个 zip；任一缺失或哈希不符即停止。
不要直接使用 GitHub Release 的 `SHA256SUMS`：它覆盖 admin/edge 等全部资产，只带两个 zip 时会报缺文件。

### Windows PowerShell

```powershell
$KitDir = $PWD
function Assert-Sha256Manifest([string]$Root) {
  Push-Location -LiteralPath $Root
  try {
    Get-Content -LiteralPath "KIT-SHA256SUMS" | ForEach-Object {
      $line = $_.Trim()
      if (-not $line) { return }
      if ($line -notmatch '^([0-9A-Fa-f]{64})\s+\*?(.+)$') {
        throw "SHA256SUMS 行格式不合法: $line"
      }
      $expected = $Matches[1].ToLowerInvariant()
      $relative = $Matches[2].Trim()
      $actual = (Get-FileHash -LiteralPath $relative -Algorithm SHA256).Hash.ToLowerInvariant()
      if ($actual -ne $expected) { throw "SHA256 不符: $relative" }
    }
  } finally {
    Pop-Location
  }
}
Assert-Sha256Manifest $KitDir
```

## 3. 解压并校验包内清单

固定使用下列版本目录；目录已存在就停止并报告。

### Linux / macOS

```bash
VERSION="1.4.2"
PLATFORM="linux-x86_64"
MCP_ZIP="CogLink-Client-MCP-${VERSION}-${PLATFORM}.zip"
SKILL_ZIP="CogLink-Client-Skill-${VERSION}.zip"
INSTALL_PARENT="$HOME/.local/lib/coglink-client"
INSTALL_DIR="$INSTALL_PARENT/$VERSION"
SKILL_PKG="$INSTALL_PARENT/CogLink-Client-Skill-$VERSION"

if [ -e "$INSTALL_DIR" ] || [ -e "$SKILL_PKG" ]; then
  die "安装目录已存在，停止: $INSTALL_DIR 或 $SKILL_PKG"
fi
mkdir -p "$INSTALL_PARENT"
unzip -q "$MCP_ZIP" -d "$INSTALL_PARENT"
mv "$INSTALL_PARENT/CogLink-Client-MCP-${VERSION}-${PLATFORM}" "$INSTALL_DIR"
unzip -q "$SKILL_ZIP" -d "$INSTALL_PARENT"

chmod 755 "$INSTALL_DIR/bin/coglink-client"
chmod 600 "$INSTALL_DIR/config/client.yaml"

(cd "$INSTALL_DIR" && check_sums SHA256SUMS) || die "MCP 包内 SHA256SUMS 失败"
(cd "$SKILL_PKG" && check_sums SHA256SUMS) || die "Skill 包内 SHA256SUMS 失败"
```

macOS 在运行上面的解压命令前，把 `PLATFORM` 改为 `macos-arm64`，`VERSION` 改为发送方包的版本。
解压命令会设置 `bin/coglink-client` 的执行位并校验清单。若已验证来源和校验和，且 Gatekeeper
因隔离属性拦截下载文件，在登记前执行 `xattr -dr com.apple.quarantine "$INSTALL_DIR"`。
登记与第 6 节的 MCP 条目使用 `"$INSTALL_DIR/config/client.yaml"`。

### Windows PowerShell

```powershell
$Version = "1.4.2"
$Platform = "windows-x86_64"
$McpZip = Join-Path $KitDir "CogLink-Client-MCP-$Version-$Platform.zip"
$SkillZip = Join-Path $KitDir "CogLink-Client-Skill-$Version.zip"
$InstallParent = Join-Path $Home "AppData\Local\CogLink\client"
$InstallDir = Join-Path $InstallParent $Version
$SkillPkg = Join-Path $InstallParent "CogLink-Client-Skill-$Version"

if (Test-Path $InstallDir) { throw "安装目录已存在: $InstallDir" }
if (Test-Path $SkillPkg) { throw "Skill 目录已存在: $SkillPkg" }
New-Item -ItemType Directory -Force -Path $InstallParent | Out-Null
Expand-Archive -LiteralPath $McpZip -DestinationPath $InstallParent
Move-Item -LiteralPath (Join-Path $InstallParent "CogLink-Client-MCP-$Version-$Platform") -Destination $InstallDir
Expand-Archive -LiteralPath $SkillZip -DestinationPath $InstallParent

Assert-Sha256Manifest $InstallDir
Assert-Sha256Manifest $SkillPkg
```

### 核对 center_id 与版本

从 `KIT-INFO.txt` 原样读取 `center_id`，不要从文件名推断。两个包内
`manifest.json` 的 `center_id`、`version` 必须与 KIT-INFO 一致。

Linux / macOS：

```bash
json_string() {
  sed -n "s/^[[:space:]]*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$2" | head -n 1
}
CENTER_ID="<从 KIT-INFO 原样填入>"
MCP_CENTER_ID="$(json_string center_id "$INSTALL_DIR/manifest.json")"
SKILL_CENTER_ID="$(json_string center_id "$SKILL_PKG/manifest.json")"
test -n "$CENTER_ID"
test "$MCP_CENTER_ID" = "$CENTER_ID" || die "MCP center_id 不匹配"
test "$SKILL_CENTER_ID" = "$CENTER_ID" || die "Skill center_id 不匹配"
test "$(json_string version "$INSTALL_DIR/manifest.json")" = "1.4.2" || die "MCP 版本不匹配"
test "$(json_string version "$SKILL_PKG/manifest.json")" = "1.4.2" || die "Skill 版本不匹配"
```

Windows PowerShell：

```powershell
$ExpectedCenterId = "<从 KIT-INFO 原样填入>"
$McpManifest = Get-Content (Join-Path $InstallDir "manifest.json") -Raw | ConvertFrom-Json
$SkillManifest = Get-Content (Join-Path $SkillPkg "manifest.json") -Raw | ConvertFrom-Json
if ($McpManifest.center_id -ne $ExpectedCenterId) { throw "MCP 包 center_id 不匹配" }
if ($SkillManifest.center_id -ne $ExpectedCenterId) { throw "Skill 包 center_id 不匹配" }
if ($McpManifest.version -ne "1.4.2") { throw "MCP 包版本不匹配" }
if ($SkillManifest.version -ne "1.4.2") { throw "Skill 包版本不匹配" }
```

不匹配就是拿错了站点包：停止，向发送方索取对应 `center_id` 的包。

## 4. 写 code.txt 并登记

code 只走独立安全渠道。不要回显、不要写进报告、不要留在命令行历史。

### Linux / macOS

```bash
cd "$INSTALL_DIR"
umask 077
printf 'Enrollment code: '
IFS= read -r -s ENROLL_CODE
printf '\n'
printf '%s\n' "$ENROLL_CODE" > code.txt
unset ENROLL_CODE
chmod 600 code.txt

bin/coglink-client init --config config/client.yaml --enrollment-code-file code.txt
```

### Windows PowerShell

```powershell
Set-Location $InstallDir
$CodePath = Join-Path $InstallDir "code.txt"
$secure = Read-Host "Enrollment code" -AsSecureString
$plain = [Net.NetworkCredential]::new("", $secure).Password
[IO.File]::WriteAllText($CodePath, $plain + "`n", [Text.UTF8Encoding]::new($false))
Remove-Variable plain, secure
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls $CodePath /inheritance:r /grant:r "${me}:(R,W)" | Out-Null

.\bin\coglink-client.exe init --config config\client.yaml --enrollment-code-file code.txt
```

Windows 没有 POSIX `0600`；上面的 ACL 等价于仅当前用户可读写。

`init` 成功后写回本终端身份并删除 `code.txt`。记录输出中的 `node_id`；它必须不是
`__enroll__`，且一个 code 只能对应一个 `node_id`。不要打开或打印 `client.yaml`。

## 5. doctor

```bash
bin/coglink-client doctor --config config/client.yaml > doctor.txt 2>&1
status=$?
cat doctor.txt
test "$status" -eq 0
grep -Fq "MCP 工具面：17 个工具" doctor.txt || die "工具面不是 17 个"
grep -Fq "结论：ok" doctor.txt || die "doctor 结论不是 ok"
```

Windows PowerShell：

```powershell
$env:PYTHONIOENCODING = "utf-8"
.\bin\coglink-client.exe doctor --config config\client.yaml *> doctor.txt
$status = $LASTEXITCODE
Get-Content -LiteralPath doctor.txt -Encoding UTF8
if ($status -ne 0) { throw "doctor 失败" }
$doctorText = Get-Content -LiteralPath doctor.txt -Raw -Encoding UTF8
if ($doctorText -notmatch "MCP 工具面：17 个工具") { throw "工具面不是 17 个" }
if ($doctorText -notmatch "结论：ok") { throw "doctor 结论不是 ok" }
```

doctor 只显示“令牌已配置”，不显示令牌值。`node_id` 必须在 init 输出、doctor 的
`配置：` 与后续 MCP 会话中保持一致；不得与其他终端共用。

## 6. 安装 MCP 条目

在安装目录执行，四个参数都必须是绝对路径：

```bash
bin/coglink-client install-mcp \
  --prefix "$PWD" \
  --binary "$PWD/bin/coglink-client" \
  --config "$PWD/config/client.yaml" \
  --result-dir "$PWD/install-result"
```

Windows PowerShell：

```powershell
.\bin\coglink-client.exe install-mcp `
  --prefix "$PWD" `
  --binary "$PWD\bin\coglink-client.exe" `
  --config "$PWD\config\client.yaml" `
  --result-dir "$PWD\install-result"
```

检查 `install-result/mcp.json` 和 `install-result/targets.json`：

- `status=configured`，且宿主目标的 `kind=written`：继续。
- `status=snippet_only`：只在宿主配置不在自动探测列表时允许；把生成的片段手工合并到
  宿主当前 MCP 配置，记录实际路径后再继续。做不到就停止。
- `status=failed`、宿主目标 `skipped`，或配置文件不可写：停止并报告，不新建或猜配置。

macOS 上的 Claude Desktop 使用 `~/Library/Application Support/Claude/claude_desktop_config.json`。
若收到 `snippet_only`，将 `share/coglink/mcp/coglink.mcp.json` 中的 `mcpServers.coglink`
条目合并到该文件的 `mcpServers`，并保留生成的绝对路径。
其他 MCP 宿主以其当前配置路径为准。

然后重启或重载宿主，打开 CogLink MCP。宿主必须出现名为 `coglink` 的 server，并列出
17 个工具。

## 7. 安装 Skill

Skill 包内容固定为：

```text
skills/coglink
skills/ask
skills/remote
skills/crip
skills/sync-data
skills/_shared
```

必须按目录整体复制到宿主文档给出的 Skill 根目录，保持目录层级，不要拍平成单文件。

Linux / macOS：

```bash
HOST_SKILL_ROOT="<宿主文档给出的 Skill 根目录>"
mkdir -p "$HOST_SKILL_ROOT"
for name in coglink ask remote crip sync-data _shared; do
  mkdir -p "$HOST_SKILL_ROOT/$name"
  cp -R "$SKILL_PKG/skills/$name/." "$HOST_SKILL_ROOT/$name/"
done
for name in coglink ask remote crip sync-data; do
  test -f "$HOST_SKILL_ROOT/$name/SKILL.md"
done
test -f "$HOST_SKILL_ROOT/_shared/tool-contract.md"
```

Windows PowerShell：

```powershell
$HostSkillRoot = "<宿主文档给出的 Skill 根目录>"
New-Item -ItemType Directory -Force -Path $HostSkillRoot | Out-Null
foreach ($name in @("coglink", "ask", "remote", "crip", "sync-data", "_shared")) {
  $target = Join-Path $HostSkillRoot $name
  New-Item -ItemType Directory -Force -Path $target | Out-Null
  Copy-Item -Path (Join-Path (Join-Path $SkillPkg "skills") "$name\*") -Destination $target -Recurse -Force
}
foreach ($name in @("coglink", "ask", "remote", "crip", "sync-data")) {
  if (-not (Test-Path (Join-Path (Join-Path $HostSkillRoot $name) "SKILL.md"))) {
    throw "Skill 不完整: $name"
  }
}
if (-not (Test-Path (Join-Path (Join-Path $HostSkillRoot "_shared") "tool-contract.md"))) {
  throw "Skill 不完整: _shared"
}
```

宿主没有 Skill 根目录时，不要臆造目录：直接读取
`$SKILL_PKG/skills/coglink/SKILL.md` 并按其相对引用使用，报告 `skills=manual`。

## 8. 验收与停止条件

全部满足才算完成：

- [ ] 如果发送方提供 `KIT-SHA256SUMS`：它、MCP 包内 `SHA256SUMS`、Skill 包内 `SHA256SUMS` 全部通过；否则记录两个 zip 的 sha256，包内 `SHA256SUMS` 仍须通过。
- [ ] 两个 `manifest.json` 的 `center_id` 与 KIT-INFO 一致，版本都是 1.4.2。
- [ ] `init` 成功；`node_id` 唯一且不是 `__enroll__`。
- [ ] `doctor` 退出 0，结论 `ok`，工具面为 17 个。
- [ ] MCP 目标已写入且宿主重载后能看到 `coglink` 的 17 个工具。
- [ ] 五个 Skill 与 `_shared` 已安装，或已按手动模式加载并记录。
- [ ] 回执和日志中没有 code、`client_token`、admin token 或密码。

遇到下列情况立即停止：

- code 过期、已使用或 401：向发送方索取**新 code**，不要重试同一个 code。
- `center_id` 不匹配：停止，这是错误站点的包。
- MCP 配置不可写，或宿主无法重启/重载：停止并报告。
- 宿主看不到 17 个工具：报告 doctor 原文和宿主实际工具列表，不要继续猜测。
- 安装后 `sync_status` 返回 401 / 控制端凭据无效，而 doctor 正常：1.4.2 client 的所有 KB HTTP
  都会自动带 `Authorization: Bearer <client_token>` 与 `X-CogLink-Node-Id: <node_id>`，无需手工
  处理。此时多半是该节点被管理员停用/删除，或 center 不是 1.4.2+；**不要重试同一 code、不要手改
  `client.yaml`**，把现象（不含任何 token）报告给管理员，由其在 `/admin/clients` 核对该 `node_id`。

## 9. 最终回执

```text
OS/arch:
site:
center_id:
public_url:
version:
install_dir:
node_id:
doctor: <ok/失败项；工具数>
MCP: client=<名称> status=<configured/snippet_only/...> target=<路径> restarted=<yes/no>
skills: <installed/manual> root=<路径或 manual>
remaining_actions:
secrets: <确认未包含 code/token/admin token>
```

回执、聊天、日志和工单中只写路径、状态和 `node_id`；**永不**写一次性 code、
`client_token`、admin token、密码或 `client.yaml` 内容。
