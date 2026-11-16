# CogLink Client - Windows build & package (one command -> one zip)
#
# Usage (from the unzipped build folder root):
#   powershell -ExecutionPolicy Bypass -File .\build-client-windows.ps1
#
# Result: dist\CogLink-Client-1.0.0-windows-x86_64.zip
# Unzip it, then double-click "try-client.cmd" to run the self-check.
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI without a BOM.

param(
    [switch]$SkipBuild,
    [string]$Version = "1.0.0",
    [string]$CenterUrl = "https://8.160.112.188:10083"
)

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$Root = if (Test-Path (Join-Path $here "tools\build.py")) { $here } else { (Resolve-Path "$here\..\..").Path }
Set-Location $Root
function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

Write-Host "== [1/4] Checking environment" -ForegroundColor Cyan
# uv is the preferred toolchain: it provisions its own Python, so a system-wide
# python install is NOT required. Check uv first, then fall back to python.
$uvExe = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvExe) {
    Write-Host "   uv not found, trying to install it ..." -ForegroundColor Yellow
    try {
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    } catch {
        Write-Host "   uv install script failed" -ForegroundColor Yellow
    }
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
    $uvExe = Get-Command uv -ErrorAction SilentlyContinue
}
if ($uvExe) {
    Write-Host "   $((& uv --version))"
    Write-Host "   ensuring a Python 3.12 toolchain (uv manages it, no system python needed)"
    # `uv python install` reports "already installed" on stderr; with
    # $ErrorActionPreference = "Stop" that native stderr becomes a terminating
    # error. Relax it for this one call only.
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & uv python install 3.12 2>&1 | Out-Null
    $ErrorActionPreference = $prevEap
} else {
    # No uv: fall back to a real system python (a Store stub prints nothing).
    $pyExe = $null
    $pyVersion = ""
    foreach ($cand in @("python", "python3", "py")) {
        if (-not (Get-Command $cand -ErrorAction SilentlyContinue)) { continue }
        $out = & $cand -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { $pyExe = $cand; $pyVersion = ("$out").Trim(); break }
    }
    if (-not $pyExe) {
        Fail @"
neither uv nor a runnable python was found. Install uv (recommended):
    powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
then reopen the terminal and run this script again.
"@
    }
    Write-Host "   Python $pyVersion ($pyExe); uv missing, will fall back to python"
}

# Invoke as:  & $buildCmd @buildPrefix tools/build.py ...
# (a plain array in the command position would be treated as one command name)
$buildCmd = if ($uvExe) { "uv" } else { "python" }
$buildPrefix = if ($uvExe) { @("run", "python") } else { @() }

Write-Host "== [2/4] uv sync --all-groups" -ForegroundColor Cyan
if ($uvExe) {
    & uv sync --all-groups
    if ($LASTEXITCODE -ne 0) { Fail "uv sync failed" }
} else {
    Write-Host "   uv missing: assuming python dependencies are already installed"
}

$existing = Join-Path $Root "dist\coglink-client.exe"
if ($SkipBuild -and (Test-Path $existing)) {
    Write-Host "== [3/4] -SkipBuild: reusing dist\coglink-client.exe" -ForegroundColor Cyan
    $env:COGLINK_BUILD_PLATFORM = "windows-x86_64"
    & $buildCmd @buildPrefix tools/build.py --only client --assemble-only
    if ($LASTEXITCODE -ne 0) { Fail "assemble failed" }
} else {
    Write-Host "== [3/4] Building coglink-client.exe (3-6 minutes)" -ForegroundColor Cyan
    $env:COGLINK_BUILD_PLATFORM = "windows-x86_64"
    & $buildCmd @buildPrefix tools/build.py --only client
    if ($LASTEXITCODE -ne 0) { Fail "build.py failed" }
}

Write-Host "== [4/4] Assembling the package" -ForegroundColor Cyan
$exe = Join-Path $Root "dist\coglink-client.exe"
if (-not (Test-Path $exe)) { Fail "coglink-client.exe not found" }

$packDir = Join-Path $Root "packs\coglink-client-$Version-windows-x86_64"
$stage = Join-Path $Root "dist\pkg-client"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
$pkg = Join-Path $stage "CogLink-Client-$Version-windows-x86_64"
New-Item -ItemType Directory -Force -Path (Join-Path $pkg "bin") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $pkg "workspace") | Out-Null

Copy-Item $exe (Join-Path $pkg "bin\coglink-client.exe")
if (Test-Path $packDir) {
    foreach ($d in @("mcp", "skills")) {
        $src = Join-Path $packDir $d
        if (Test-Path $src) { Copy-Item -Recurse $src (Join-Path $pkg $d) }
    }
    foreach ($f in @("LICENSE", "THIRD-PARTY-NOTICES.md")) {
        $src = Join-Path $packDir $f
        if (Test-Path $src) { Copy-Item $src (Join-Path $pkg $f) }
    }
}

$clientYaml = @"
version: 1
client:
  id: "01M7FNRZTPEQSX9QJXA3NSZW41"
  name: "office-pc"
center:
  ws_url: "wss://HOST/ws/v1/client"
  api_url: "URL/api/v1"
  tls_verify: false
  connect_timeout_ms: 5000
  reconnect_min_ms: 1000
  reconnect_max_ms: 30000
credentials:
  token: "QlfHimIUYvXeSvklVjwIB3nhzZ4NzQTibyHIuPwvkj0"
  token_store: "inline"
knowledge:
  node_id: "01M7FNRZTPEQSX9QJXA3NSZW41"
  workspace: "workspace"
  state_dir: "state"
  ignore_file: ".coglinkignore"
  version_check_timeout_ms: 5000
  download_timeout_ms: 60000
  max_bundle_mb: 200
  max_file_mb: 5
logging:
  level: "info"
  file: "logs/client.log"
"@
$uri = [Uri]$CenterUrl
$clientYaml = $clientYaml.Replace("HOST", $uri.Authority).Replace("URL", $CenterUrl.TrimEnd('/'))
Set-Content -Path (Join-Path $pkg "client.yaml") -Value $clientYaml -Encoding ASCII
Set-Content -Path (Join-Path $pkg "workspace\README.txt") -Value "CogLink workspace" -Encoding ASCII

$tryScript = @"
@echo off
setlocal
cd /d "%~dp0"
title CogLink Client - self check
set "HOME=%CD%\home"
if not exist "%HOME%\.config\coglink" mkdir "%HOME%\.config\coglink"
copy /y client.yaml "%HOME%\.config\coglink\client.yaml" >nul
echo ============================================
echo  CogLink Client - doctor
echo ============================================
bin\coglink-client.exe doctor
echo.
echo Exit code: %errorlevel%
echo.
pause
"@
Set-Content -Path (Join-Path $pkg "try-client.cmd") -Value $tryScript -Encoding ASCII

$agentDoc = Join-Path $Root "AGENT-INSTALL.md"
if (Test-Path $agentDoc) { Copy-Item $agentDoc (Join-Path $pkg "AGENT-INSTALL.md") }

# ---- install entrypoints: install.sh / install.ps1 / uninstall.* (ASCII only) -
# Generated at package time so the packaged installer always carries this
# build's version. All scripts implement the same steps; keep them in sync:
#   read %USERPROFILE%\.coglink-client\install.json -> fresh | uptodate | upgrade
#   binary  -> %LOCALAPPDATA%\CogLink\client\coglink-client.exe
#   config  -> %USERPROFILE%\.config\coglink\client.yaml  (kept unless -ForceConfig)
#   skills  -> %USERPROFILE%\.claude\skills\<name>\        (overwrites, -SkillsDir to move)
#   state   -> %USERPROFILE%\.coglink-client\install.json
#   check   -> coglink-client.exe doctor (last line = result)
#   mcp     -> detect agent client dirs, then `coglink-client.exe install-mcp --target <name>`
#   uninstall -> remove the install dir and state dir; keep the config unless -Purge
$installSh = @'
#!/usr/bin/env bash
# CogLink Client installer / upgrader.
#
# Usage:
#   bash ./install.sh [--skills-dir <path>] [--force-config] [--no-mcp]
#
# Safe to run repeatedly (idempotent). Steps:
#   1. read ~/.coglink-client/install.json -> mode=fresh | uptodate | upgrade
#   2. install bin/coglink-client -> ~/.local/lib/coglink-client/coglink-client
#      (on upgrade the previous binary is kept as coglink-client.bak)
#   3. install client.yaml -> ~/.config/coglink/client.yaml
#      (an existing config is kept unless --force-config is given)
#   4. install every skills/<name>/ -> ~/.claude/skills/<name> (overwrites)
#   5. write ~/.coglink-client/install.json
#   6. run `coglink-client doctor` with the new binary as a self-check
#   7. register MCP entries for every agent client dir that exists (default)
#
# Exit code: 0 on success; non-zero on failure (raw error goes to stderr).
# ASCII only.

set -eu

PKG_VERSION="__PKG_VERSION__"
PKG_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

die() {
    echo "install: $*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
CogLink Client installer (Linux/macOS)

  bash ./install.sh [--skills-dir <path>] [--force-config] [--no-mcp]

  --skills-dir <path>  install Skills under <path> (default: ~/.claude/skills)
  --force-config       overwrite an existing ~/.config/coglink/client.yaml
  --no-mcp             do not register the coglink MCP entry automatically
  -h, --help           show this help

MCP registration is on by default: every known agent client directory that
exists is registered with `coglink-client install-mcp --target <name>`.
The same version re-run reports mode=uptodate; a newer package reports
mode=upgrade and keeps the previous binary as .bak.
EOF
}

SKILLS_DIR=""
FORCE_CONFIG=0
MCP_ENABLE=1
while [ $# -gt 0 ]; do
    case "$1" in
        --skills-dir)
            [ $# -ge 2 ] || die "--skills-dir needs a path"
            SKILLS_DIR=$2
            shift
            ;;
        --skills-dir=*) SKILLS_DIR=${1#*=} ;;
        --force-config) FORCE_CONFIG=1 ;;
        --mcp) MCP_ENABLE=1 ;;
        --no-mcp) MCP_ENABLE=0 ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "install: unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

[ -n "${HOME:-}" ] || die "HOME is not set"
[ -f "$PKG_DIR/bin/coglink-client" ] || die "package is incomplete: bin/coglink-client is missing"
[ -f "$PKG_DIR/client.yaml" ] || die "package is incomplete: client.yaml is missing"

STATE_DIR="$HOME/.coglink-client"
STATE="$STATE_DIR/install.json"
LIB_DIR="$HOME/.local/lib/coglink-client"
BIN="$LIB_DIR/coglink-client"
CONFIG_DIR="$HOME/.config/coglink"
CONFIG="$CONFIG_DIR/client.yaml"
[ -n "$SKILLS_DIR" ] || SKILLS_DIR="$HOME/.claude/skills"
case "$SKILLS_DIR" in
    /*) ;;
    *) SKILLS_DIR="$PWD/$SKILLS_DIR" ;;
esac

# Snapshot the agent client dirs BEFORE this installer creates
# ~/.claude/skills; otherwise that new directory would look like a client.
HAVE_WORKBUDDY=0; [ -d "$HOME/.workbuddy" ] && HAVE_WORKBUDDY=1
HAVE_PI=0; [ -d "$HOME/.pi/agent" ] && HAVE_PI=1
HAVE_CURSOR=0; [ -d "$HOME/.cursor" ] && HAVE_CURSOR=1
HAVE_CLAUDE=0; [ -d "$HOME/.claude" ] && HAVE_CLAUDE=1
HAVE_TRAE=0
if [ -n "${APPDATA:-}" ] && [ -d "$APPDATA/Trae/User" ]; then HAVE_TRAE=1; fi
if [ -d "$HOME/.trae" ]; then HAVE_TRAE=1; fi

# ---- 1. read the previous install state
OLD_VERSION=""
if [ -f "$STATE" ]; then
    OLD_VERSION=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$STATE" | head -n 1)
fi
if [ -z "$OLD_VERSION" ]; then
    MODE=fresh
    MODE_TEXT="fresh"
elif [ "$OLD_VERSION" = "$PKG_VERSION" ]; then
    MODE=uptodate
    MODE_TEXT="uptodate"
else
    MODE=upgrade
    MODE_TEXT="upgrade ($OLD_VERSION -> $PKG_VERSION)"
fi

# ---- 2. install the binary (keep the old one as .bak on upgrade only)
mkdir -p "$LIB_DIR" || die "cannot create $LIB_DIR"
if [ "$MODE" = upgrade ] && [ -f "$BIN" ]; then
    cp -p "$BIN" "$BIN.bak" || die "cannot back up $BIN"
fi
cp "$PKG_DIR/bin/coglink-client" "$BIN" || die "cannot install $BIN"
chmod 0755 "$BIN" || die "cannot chmod $BIN"

# ---- 3. install the config (never clobber an existing one by default)
mkdir -p "$CONFIG_DIR" || die "cannot create $CONFIG_DIR"
if [ -f "$CONFIG" ] && [ "$FORCE_CONFIG" -eq 0 ]; then
    CONFIG_NOTE="kept existing"
else
    if [ -f "$CONFIG" ]; then
        CONFIG_NOTE="overwritten"
    else
        CONFIG_NOTE="installed"
    fi
    cp "$PKG_DIR/client.yaml" "$CONFIG" || die "cannot install $CONFIG"
    chmod 0600 "$CONFIG" || die "cannot chmod $CONFIG"
fi

# ---- 4. install the Skills, one directory per Skill (docs are stateless: overwrite)
SKILL_COUNT=0
SKILLS_JSON=""
if [ -d "$PKG_DIR/skills" ]; then
    mkdir -p "$SKILLS_DIR" || die "cannot create $SKILLS_DIR"
    for src in "$PKG_DIR"/skills/*; do
        [ -d "$src" ] || continue
        name=$(basename -- "$src")
        [ -n "$name" ] || continue
        dest="$SKILLS_DIR/$name"
        rm -rf "$dest" || die "cannot replace $dest"
        cp -R "$src" "$dest" || die "cannot install $dest"
        if [ -f "$src/SKILL.md" ]; then
            SKILL_COUNT=$((SKILL_COUNT + 1))
            if [ -z "$SKILLS_JSON" ]; then
                SKILLS_JSON="\"$name\""
            else
                SKILLS_JSON="$SKILLS_JSON, \"$name\""
            fi
        fi
    done
fi

# ---- 5. record the install state
json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}
mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
STAMP=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
cat > "$STATE" <<JSON
{
  "version": "$(json_escape "$PKG_VERSION")",
  "installed_at": "$STAMP",
  "binary": "$(json_escape "$BIN")",
  "config": "$(json_escape "$CONFIG")",
  "skills_dir": "$(json_escape "$SKILLS_DIR")",
  "skills": [$SKILLS_JSON]
}
JSON

# ---- 6. self-check with the freshly installed binary
# Run inside the state dir so the relative state_dir/workspace from client.yaml
# land in one stable place instead of the unpack directory.
cd "$STATE_DIR" || die "cannot enter $STATE_DIR"
DOCTOR_RC=0
DOCTOR_OUT=$("$BIN" doctor --config "$CONFIG" 2>&1) || DOCTOR_RC=$?
if [ "$DOCTOR_RC" -ne 0 ]; then
    printf '%s\n' "$DOCTOR_OUT" >&2
    echo "install: self-check failed (coglink-client doctor exited $DOCTOR_RC)" >&2
    echo "install: status FAILED; binary/config/Skills are in place, fix the error above and rerun" >&2
    exit "$DOCTOR_RC"
fi
LAST_LINE=$(printf '%s\n' "$DOCTOR_OUT" | sed -n '$p')
TOOLS_LINE=$(printf '%s\n' "$DOCTOR_OUT" | sed -n 's/^  MCP /MCP /p' | head -n 1)
# doctor appends the tool-name list in a full-width parenthesis; keep the count only.
FULLWIDTH_PAREN=$(printf '\xef\xbc\x88')
TOOLS_LINE=${TOOLS_LINE%%"$FULLWIDTH_PAREN"*}
if [ -n "$TOOLS_LINE" ]; then
    SELF_CHECK="$TOOLS_LINE / $LAST_LINE"
else
    SELF_CHECK=$LAST_LINE
fi

# ---- 7. register the MCP entry with every agent client we can detect
# Each client's own config file must already exist: `install-mcp` never creates
# user-level client directories (MCPI-004). A failed target never aborts the
# install; it is reported on the `mcp` summary line and the install still exits 0.
MCP_NOTE=""
MCP_OK=0
MCP_AGENT=""
MCP_ITEMS=""
if [ "$MCP_ENABLE" -eq 1 ]; then
    register_mcp() {
        _label=$1
        _target=$2
        _result_dir="$STATE_DIR/.mcp-result.$$"
        rm -rf "$_result_dir"
        mkdir -p "$_result_dir" || return 0
        _rc=0
        "$BIN" install-mcp --prefix "$LIB_DIR" --binary "$BIN" \
            --config "$CONFIG" --home "$HOME" --target "$_target" \
            --result-dir "$_result_dir" >/dev/null 2>&1 || _rc=$?
        _status=""
        _reason=""
        if [ -f "$_result_dir/mcp.json" ]; then
            _status=$(sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
                "$_result_dir/mcp.json" | head -n 1)
            _reason=$(sed -n 's/.*"reason"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
                "$_result_dir/mcp.json" | head -n 1)
        fi
        rm -rf "$_result_dir"
        if [ "$_rc" -eq 0 ] && [ "$_status" = "configured" ]; then
            if [ -z "$MCP_ITEMS" ]; then
                MCP_ITEMS=$_label
            else
                MCP_ITEMS="$MCP_ITEMS, $_label"
            fi
            [ -n "$MCP_AGENT" ] || MCP_AGENT=$_label
            MCP_OK=$((MCP_OK + 1))
        else
            [ -n "$_status" ] || _status="exit $_rc"
            [ -n "$_reason" ] || _reason=$_status
            if [ -z "$MCP_ITEMS" ]; then
                MCP_ITEMS="$_label FAILED ($_reason)"
            else
                MCP_ITEMS="$MCP_ITEMS, $_label FAILED ($_reason)"
            fi
        fi
        return 0
    }

    # Ordered by preference: workbuddy first, so `next` names it when present.
    if [ "$HAVE_WORKBUDDY" -eq 1 ]; then register_mcp workbuddy workbuddy; fi
    if [ "$HAVE_PI" -eq 1 ]; then register_mcp pi pi; fi
    if [ "$HAVE_CURSOR" -eq 1 ]; then register_mcp cursor cursor; fi
    if [ "$HAVE_CLAUDE" -eq 1 ]; then register_mcp claude claude-code; fi
    if [ "$HAVE_TRAE" -eq 1 ]; then register_mcp trae trae-work; fi

    if [ -n "$MCP_ITEMS" ]; then
        MCP_NOTE=$MCP_ITEMS
    else
        MCP_NOTE="skipped (no agent config dir found)"
    fi
else
    MCP_NOTE="disabled (--no-mcp)"
fi

MCP_TOOL_COUNT=$(printf '%s\n' "$TOOLS_LINE" | grep -o '[0-9][0-9]*' | head -n 1)
[ -n "$MCP_TOOL_COUNT" ] || MCP_TOOL_COUNT=17
case "$MCP_AGENT" in
    workbuddy) MCP_AGENT_NAME="WorkBuddy" ;;
    pi) MCP_AGENT_NAME="Pi" ;;
    cursor) MCP_AGENT_NAME="Cursor" ;;
    claude) MCP_AGENT_NAME="Claude Code" ;;
    trae) MCP_AGENT_NAME="Trae" ;;
    *) MCP_AGENT_NAME="" ;;
esac
if [ "$MCP_OK" -gt 0 ]; then
    MCP_NEXT="restart $MCP_AGENT_NAME (or reload its MCP servers) to pick up the $MCP_TOOL_COUNT tools"
else
    MCP_NEXT="run  coglink-client install-mcp --target <your-agent>  then restart it"
fi

show_path() {
    case "$1" in
        "$HOME"/*) printf '~%s' "${1#"$HOME"}" ;;
        "$HOME") printf '~' ;;
        *) printf '%s' "$1" ;;
    esac
}

printf 'CogLink Client %s\n' "$PKG_VERSION"
printf '  %-12s: %s\n' "mode" "$MODE_TEXT"
printf '  %-12s: %s\n' "binary" "$(show_path "$BIN")"
printf '  %-12s: %s\n' "config" "$(show_path "$CONFIG") ($CONFIG_NOTE)"
printf '  %-12s: %s\n' "skills" "$SKILL_COUNT -> $(show_path "$SKILLS_DIR")"
printf '  %-12s: %s\n' "mcp" "$MCP_NOTE"
printf '  %-12s: %s\n' "self-check" "$SELF_CHECK"
printf '  %-12s: %s\n' "status" "OK"
printf '  %-12s: %s\n' "next" "$MCP_NEXT"
exit 0
'@
$installSh = $installSh.Replace("__PKG_VERSION__", $Version).Replace("`r`n", "`n")
Set-Content -Path (Join-Path $pkg "install.sh") -Value $installSh -Encoding ASCII

$installPs1 = @'
# CogLink Client installer / upgrader (Windows).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 [-SkillsDir <path>] [-ForceConfig] [-NoMcp]
#
# Safe to run repeatedly (idempotent). Steps:
#   1. read %USERPROFILE%\.coglink-client\install.json -> fresh | uptodate | upgrade
#   2. install bin\coglink-client.exe -> %LOCALAPPDATA%\CogLink\client\coglink-client.exe
#      (on upgrade the previous binary is kept as coglink-client.exe.bak)
#   3. install client.yaml -> %USERPROFILE%\.config\coglink\client.yaml
#      (an existing config is kept unless -ForceConfig is given)
#   4. install every skills\<name>\ -> %USERPROFILE%\.claude\skills\<name> (overwrites)
#   5. write %USERPROFILE%\.coglink-client\install.json
#   6. run "coglink-client doctor" with the new binary as a self-check
#   7. register MCP entries for every agent client dir that exists (default)
#
# Exit code: 0 on success; non-zero on failure (raw error goes to stderr).
# ASCII only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI without a BOM.

[CmdletBinding()]
param(
    [string]$SkillsDir = "",
    [switch]$ForceConfig,
    [switch]$NoMcp
)

$ErrorActionPreference = "Stop"
$PkgVersion = "__PKG_VERSION__"
$pkgDir = $PSScriptRoot

function Fail($message) {
    [Console]::Error.WriteLine("install: $message")
    exit 1
}

$userProfile = $env:USERPROFILE
if (-not $userProfile) { $userProfile = [Environment]::GetFolderPath("UserProfile") }
if (-not $userProfile) { Fail "USERPROFILE is not set" }
$localAppData = $env:LOCALAPPDATA
if (-not $localAppData) { $localAppData = Join-Path $userProfile "AppData\Local" }
$appData = $env:APPDATA
if (-not $appData) { $appData = Join-Path $userProfile "AppData\Roaming" }

$stateDir = Join-Path $userProfile ".coglink-client"
$stateFile = Join-Path $stateDir "install.json"
# kb_reindex refuses to run when the configured workspace is missing.
New-Item -ItemType Directory -Force -Path (Join-Path $stateDir "workspace") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $stateDir "logs") | Out-Null
$libDir = Join-Path $localAppData "CogLink\client"
$binPath = Join-Path $libDir "coglink-client.exe"
$configDir = Join-Path $userProfile ".config\coglink"
$configPath = Join-Path $configDir "client.yaml"
if (-not $SkillsDir) { $SkillsDir = Join-Path $userProfile ".claude\skills" }
if (-not [System.IO.Path]::IsPathRooted($SkillsDir)) {
    $SkillsDir = Join-Path (Get-Location).Path $SkillsDir
}

$binSrc = Join-Path $pkgDir "bin\coglink-client.exe"
$configSrc = Join-Path $pkgDir "client.yaml"
if (-not (Test-Path $binSrc)) { Fail "package is incomplete: bin\coglink-client.exe is missing" }
if (-not (Test-Path $configSrc)) { Fail "package is incomplete: client.yaml is missing" }

# Snapshot the agent client dirs BEFORE this installer creates
# .claude\skills; otherwise that new directory would look like a client.
$haveWorkbuddy = Test-Path (Join-Path $userProfile ".workbuddy")
$havePi = Test-Path (Join-Path $userProfile ".pi\agent")
$haveCursor = Test-Path (Join-Path $userProfile ".cursor")
$haveClaude = Test-Path (Join-Path $userProfile ".claude")
$haveTrae = (Test-Path (Join-Path $appData "Trae\User")) -or (Test-Path (Join-Path $userProfile ".trae"))

# ---- 1. read the previous install state
$oldVersion = ""
if (Test-Path $stateFile) {
    try {
        $state = Get-Content -Raw -Path $stateFile | ConvertFrom-Json
        if ($state.version) { $oldVersion = [string]$state.version }
    } catch {
        $oldVersion = ""
    }
}
if (-not $oldVersion) {
    $mode = "fresh"
    $modeText = "fresh"
} elseif ($oldVersion -eq $PkgVersion) {
    $mode = "uptodate"
    $modeText = "uptodate"
} else {
    $mode = "upgrade"
    $modeText = "upgrade ($oldVersion -> $PkgVersion)"
}

# ---- 2. install the binary (keep the old one as .bak on upgrade only)
if (-not (Test-Path $libDir)) { New-Item -ItemType Directory -Force -Path $libDir | Out-Null }
if (($mode -eq "upgrade") -and (Test-Path $binPath)) {
    Copy-Item -Path $binPath -Destination "$binPath.bak" -Force
}
Copy-Item -Path $binSrc -Destination $binPath -Force

# ---- 3. install the config (never clobber an existing one by default)
if (-not (Test-Path $configDir)) { New-Item -ItemType Directory -Force -Path $configDir | Out-Null }
if ((Test-Path $configPath) -and (-not $ForceConfig)) {
    $configNote = "kept existing"
} else {
    if (Test-Path $configPath) { $configNote = "overwritten" } else { $configNote = "installed" }
    Copy-Item -Path $configSrc -Destination $configPath -Force
}

# ---- 4. install the Skills, one directory per Skill (docs are stateless: overwrite)
$skillCount = 0
$skillNames = @()
$skillsSrc = Join-Path $pkgDir "skills"
if (Test-Path $skillsSrc) {
    if (-not (Test-Path $SkillsDir)) { New-Item -ItemType Directory -Force -Path $SkillsDir | Out-Null }
    foreach ($dir in (Get-ChildItem -Path $skillsSrc -Directory)) {
        $dest = Join-Path $SkillsDir $dir.Name
        if (Test-Path $dest) { Remove-Item -Recurse -Force -Path $dest }
        Copy-Item -Recurse -Path $dir.FullName -Destination $dest
        if (Test-Path (Join-Path $dir.FullName "SKILL.md")) {
            $skillCount = $skillCount + 1
            $skillNames += $dir.Name
        }
    }
}

# ---- 5. record the install state
if (-not (Test-Path $stateDir)) { New-Item -ItemType Directory -Force -Path $stateDir | Out-Null }
$stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
$stateObject = [ordered]@{
    version      = $PkgVersion
    installed_at = $stamp
    binary       = $binPath
    config       = $configPath
    skills_dir   = $SkillsDir
    skills       = @($skillNames)
}
$stateObject | ConvertTo-Json | Set-Content -Path $stateFile -Encoding UTF8

# ---- 6. self-check with the freshly installed binary
# Run inside the state dir so the relative state_dir/workspace from client.yaml
# land in one stable place instead of the unpack directory.
Push-Location $stateDir
$doctorOut = @()
$doctorRc = 0
$previousEncoding = [Console]::OutputEncoding
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$previousEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $doctorOut = @(& $binPath doctor --config $configPath 2>&1)
    $doctorRc = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $previousEap
    try { [Console]::OutputEncoding = $previousEncoding } catch { }
    Pop-Location
}
$lines = @($doctorOut | ForEach-Object { [string]$_ })
if ($doctorRc -ne 0) {
    foreach ($line in $lines) { [Console]::Error.WriteLine($line) }
    [Console]::Error.WriteLine("install: self-check failed (coglink-client doctor exited $doctorRc)")
    [Console]::Error.WriteLine("install: status FAILED; binary/config/Skills are in place, fix the error above and rerun")
    exit $doctorRc
}
$lastLine = ""
if ($lines.Count -gt 0) { $lastLine = $lines[$lines.Count - 1] }
$toolsLine = ""
foreach ($line in $lines) {
    if ($line -match '^  MCP ') { $toolsLine = $line.Substring(2); break }
}
# doctor appends the tool-name list in a full-width parenthesis; keep the count only.
$parenIndex = $toolsLine.IndexOf([char]0xFF08)
if ($parenIndex -ge 0) { $toolsLine = $toolsLine.Substring(0, $parenIndex) }
$toolsLine = $toolsLine.Trim()
if ($toolsLine) { $selfCheck = "$toolsLine / $lastLine" } else { $selfCheck = $lastLine }

# ---- 7. register the MCP entry with every agent client we can detect
# Each client's config file must already exist: `install-mcp` never creates
# user-level client directories (MCPI-004). A failed target never aborts the
# install; it is reported on the `mcp` summary line and the install exits 0.
$mcpItems = @()
$mcpOk = 0
$mcpAgent = ""
$mcpNote = ""
if (-not $NoMcp) {
    $mcpCandidates = @(
        @{ label = "workbuddy"; target = "workbuddy"; present = $haveWorkbuddy },
        @{ label = "pi"; target = "pi"; present = $havePi },
        @{ label = "cursor"; target = "cursor"; present = $haveCursor },
        @{ label = "claude"; target = "claude-code"; present = $haveClaude },
        @{ label = "trae"; target = "trae-work"; present = $haveTrae }
    )
    foreach ($candidate in $mcpCandidates) {
        if (-not $candidate.present) { continue }
        $mcpResultDir = Join-Path $stateDir (".mcp-result." + $PID)
        if (Test-Path $mcpResultDir) { Remove-Item -Recurse -Force $mcpResultDir }
        New-Item -ItemType Directory -Force -Path $mcpResultDir | Out-Null
        $mcpRc = 0
        $mcpPreviousEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $mcpOut = @(& $binPath install-mcp --prefix $libDir --binary $binPath `
                --config $configPath --home $userProfile --target $candidate.target `
                --result-dir $mcpResultDir 2>&1)
            $mcpRc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $mcpPreviousEap
        }
        $mcpStatus = ""
        $mcpReason = ""
        $mcpJson = Join-Path $mcpResultDir "mcp.json"
        if (Test-Path $mcpJson) {
            try {
                $mcpPayload = Get-Content -Raw -Path $mcpJson | ConvertFrom-Json
                if ($mcpPayload.status) { $mcpStatus = [string]$mcpPayload.status }
                $mcpTargets = @($mcpPayload.targets)
                if (($mcpTargets.Count -gt 0) -and $mcpTargets[0].reason) {
                    $mcpReason = [string]$mcpTargets[0].reason
                }
            } catch { }
        }
        if (Test-Path $mcpResultDir) { Remove-Item -Recurse -Force $mcpResultDir }
        if (($mcpRc -eq 0) -and ($mcpStatus -eq "configured")) {
            $mcpItems += $candidate.label
            if (-not $mcpAgent) { $mcpAgent = $candidate.label }
            $mcpOk = $mcpOk + 1
        } else {
            if (-not $mcpStatus) { $mcpStatus = "exit $mcpRc" }
            if (-not $mcpReason) { $mcpReason = $mcpStatus }
            $mcpItems += ("{0} FAILED ({1})" -f $candidate.label, $mcpReason)
        }
    }
    if ($mcpItems.Count -gt 0) {
        $mcpNote = ($mcpItems -join ", ")
    } else {
        $mcpNote = "skipped (no agent config dir found)"
    }
} else {
    $mcpNote = "disabled (--no-mcp)"
}

$mcpToolCount = "17"
if ($toolsLine) {
    $mcpToolMatch = [regex]::Match($toolsLine, "\d+")
    if ($mcpToolMatch.Success) { $mcpToolCount = $mcpToolMatch.Value }
}
$mcpAgentNames = @{
    workbuddy = "WorkBuddy"
    pi        = "Pi"
    cursor    = "Cursor"
    claude    = "Claude Code"
    trae      = "Trae"
}
if ($mcpOk -gt 0) {
    $mcpNext = "restart {0} (or reload its MCP servers) to pick up the {1} tools" -f $mcpAgentNames[$mcpAgent], $mcpToolCount
} else {
    $mcpNext = "run  coglink-client install-mcp --target <your-agent>  then restart it"
}

function Show-Path($path) {
    if ($path.StartsWith($userProfile, [StringComparison]::OrdinalIgnoreCase)) {
        return "~" + $path.Substring($userProfile.Length)
    }
    return $path
}

function Write-Line($label, $value) {
    Write-Output ("  {0,-12}: {1}" -f $label, $value)
}

Write-Output ("CogLink Client {0}" -f $PkgVersion)
Write-Line "mode" $modeText
Write-Line "binary" (Show-Path $binPath)
Write-Line "config" ("{0} ({1})" -f (Show-Path $configPath), $configNote)
Write-Line "skills" ("{0} -> {1}" -f $skillCount, (Show-Path $SkillsDir))
Write-Line "mcp" $mcpNote
Write-Line "self-check" $selfCheck
Write-Line "status" "OK"
Write-Line "next" $mcpNext
exit 0
'@
$installPs1 = $installPs1.Replace("__PKG_VERSION__", $Version)
Set-Content -Path (Join-Path $pkg "install.ps1") -Value $installPs1 -Encoding ASCII

$uninstallPs1 = @'
# CogLink Client uninstaller (Windows).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 [-Purge]
#
# Steps:
#   1. remove %LOCALAPPDATA%\CogLink\client (binary + install dir)
#   2. remove %USERPROFILE%\.coglink-client (install.json + client state)
#   3. keep %USERPROFILE%\.config\coglink\client.yaml unless -Purge is given
#   4. print every path it removed or kept
#
# -Purge also deletes the config so a later install reports mode=fresh again.
# Exit code: 0 on success; non-zero on failure (raw error goes to stderr).
# ASCII only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI without a BOM.

[CmdletBinding()]
param(
    [switch]$Purge
)

$ErrorActionPreference = "Stop"

function Fail($message) {
    [Console]::Error.WriteLine("uninstall: $message")
    exit 1
}

$userProfile = $env:USERPROFILE
if (-not $userProfile) { $userProfile = [Environment]::GetFolderPath("UserProfile") }
if (-not $userProfile) { Fail "USERPROFILE is not set" }
$localAppData = $env:LOCALAPPDATA
if (-not $localAppData) { $localAppData = Join-Path $userProfile "AppData\Local" }

$libDir = Join-Path $localAppData "CogLink\client"
$stateDir = Join-Path $userProfile ".coglink-client"
$configDir = Join-Path $userProfile ".config\coglink"
$configPath = Join-Path $configDir "client.yaml"

function Show-Path($path) {
    if ($path.StartsWith($userProfile, [StringComparison]::OrdinalIgnoreCase)) {
        return "~" + $path.Substring($userProfile.Length)
    }
    return $path
}

function Write-Line($label, $value) {
    Write-Output ("  {0,-8}: {1}" -f $label, $value)
}

Write-Output ("CogLink Client uninstall (purge=" + [string]$Purge + ")")

if (Test-Path $libDir) {
    Remove-Item -Recurse -Force -Path $libDir
    Write-Line "removed" ("install dir " + (Show-Path $libDir))
} else {
    Write-Line "removed" ("install dir " + (Show-Path $libDir) + " (not found)")
}

if (Test-Path $stateDir) {
    Remove-Item -Recurse -Force -Path $stateDir
    Write-Line "removed" ("state dir " + (Show-Path $stateDir) + " (includes install.json)")
} else {
    Write-Line "removed" ("state dir " + (Show-Path $stateDir) + " (not found)")
}

if ($Purge) {
    if (Test-Path $configPath) {
        Remove-Item -Force -Path $configPath
        Write-Line "removed" ("config " + (Show-Path $configPath))
    } else {
        Write-Line "removed" ("config " + (Show-Path $configPath) + " (not found)")
    }
    if ((Test-Path $configDir) -and -not (Get-ChildItem -Path $configDir -Force)) {
        Remove-Item -Force -Path $configDir
    }
} else {
    if (Test-Path $configPath) {
        Write-Line "kept" ("config " + (Show-Path $configPath) + " (use -Purge to remove)")
    } else {
        Write-Line "kept" ("config " + (Show-Path $configPath) + " (not found)")
    }
}

Write-Line "status" "OK"
exit 0
'@
Set-Content -Path (Join-Path $pkg "uninstall.ps1") -Value $uninstallPs1 -Encoding ASCII

Add-Type -AssemblyName System.IO.Compression.FileSystem
$outZip = Join-Path $Root "dist\CogLink-Client-$Version-windows-x86_64.zip"
if (Test-Path $outZip) { Remove-Item -Force $outZip }
[System.IO.Compression.ZipFile]::CreateFromDirectory($stage, $outZip)
Remove-Item -Recurse -Force $stage

$hash = (Get-FileHash $outZip -Algorithm MD5).Hash.ToLower()
Write-Host ""

# The pipeline step above also emits its own zip + index, which describe the
# intermediate artifact rather than the one this script builds. Drop them so a
# stale index cannot point at a file nobody ships.
Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $Root "dist\coglink-index.json")
Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $Root "dist\index.md5")
Get-ChildItem -Path (Join-Path $Root "dist") -Filter "coglink-client-*.zip*" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

Write-Host "== DONE" -ForegroundColor Green
Write-Host ("   {0}" -f $outZip)
Write-Host ("   {0:N1} MB  md5={1}" -f ((Get-Item $outZip).Length / 1MB), $hash)
Write-Host "   Next: unzip, then double-click try-client.cmd" -ForegroundColor Green
