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

Add-Type -AssemblyName System.IO.Compression.FileSystem
$outZip = Join-Path $Root "dist\CogLink-Client-$Version-windows-x86_64.zip"
if (Test-Path $outZip) { Remove-Item -Force $outZip }
[System.IO.Compression.ZipFile]::CreateFromDirectory($stage, $outZip)
Remove-Item -Recurse -Force $stage

$hash = (Get-FileHash $outZip -Algorithm MD5).Hash.ToLower()
Write-Host ""
Write-Host "== DONE" -ForegroundColor Green
Write-Host ("   {0}" -f $outZip)
Write-Host ("   {0:N1} MB  md5={1}" -f ((Get-Item $outZip).Length / 1MB), $hash)
Write-Host "   Next: unzip, then double-click try-client.cmd" -ForegroundColor Green
