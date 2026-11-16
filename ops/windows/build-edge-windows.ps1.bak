# CogLink Edge - Windows build & package (one command -> one zip)
#
# Usage (from the unzipped build folder root):
#   powershell -ExecutionPolicy Bypass -File .\build-edge-windows.ps1
#
# Result:
#   dist\CogLink-Edge-1.0.0-windows-x86_64.zip
#   Unzip it, then double-click "start-edge.cmd".
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI,
# so non-ASCII text without a BOM turns into mojibake and breaks parsing.

param(
    [string]$EnrollToken = "",
    [switch]$SkipBuild,
    [string]$CenterUrl = "https://8.160.112.188:10083",
    [string]$Version = "1.0.0"
)

$ErrorActionPreference = "Stop"

$here = $PSScriptRoot
$Root = if (Test-Path (Join-Path $here "tools\build.py")) { $here } else { (Resolve-Path "$here\..\..").Path }
Set-Location $Root

function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

Write-Host "== [1/5] Checking environment" -ForegroundColor Cyan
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
if ($pyVersion -ne "3.12") { Write-Host "   WARNING: verified on 3.12 only." -ForegroundColor Yellow }

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) { Fail "uv not found. Install: powershell -c `"irm https://astral.sh/uv/install.ps1 | iex`" then reopen." }
Write-Host "   uv $(uv --version)"

# Invoke as:  & $buildCmd @buildPrefix tools/build.py ...
# (a plain array in the command position would be treated as one command name)
$buildCmd = if ($uvExe) { "uv" } else { "python" }
$buildPrefix = if ($uvExe) { @("run", "python") } else { @() }

Write-Host "== [2/5] Resolving enroll token" -ForegroundColor Cyan
if (-not $EnrollToken) {
    $tokenFile = Join-Path $Root "enroll-token.txt"
    if (Test-Path $tokenFile) {
        $EnrollToken = (Get-Content $tokenFile -Raw).Trim()
        Write-Host "   read from enroll-token.txt"
    }
}
if (-not $EnrollToken) { Fail "no enroll token: pass -EnrollToken or put it in enroll-token.txt" }
Write-Host ("   token: {0}...{1}" -f $EnrollToken.Substring(0, 4), $EnrollToken.Substring($EnrollToken.Length - 4))

$existingExe = Join-Path $Root "dist\coglink-edge.exe"
if ($SkipBuild -and (Test-Path $existingExe)) {
    Write-Host "== [3/5] uv sync --all-groups" -ForegroundColor Cyan
    & uv sync --all-groups
    if ($LASTEXITCODE -ne 0) { Fail "uv sync failed (exit $LASTEXITCODE)" }
    Write-Host "== [4/5] -SkipBuild: reusing dist\coglink-edge.exe (no PyInstaller run)" -ForegroundColor Cyan
    $env:COGLINK_BUILD_PLATFORM = "windows-x86_64"
    $env:COGLINK_EDGE_TOKEN = $EnrollToken
    & $buildCmd @buildPrefix tools/build.py --only edge --assemble-only
    if ($LASTEXITCODE -ne 0) { Fail "assemble failed (exit $LASTEXITCODE)" }
} else {
    Write-Host "== [3/5] uv sync --all-groups (first run: 3-8 minutes)" -ForegroundColor Cyan
    & uv sync --all-groups
    if ($LASTEXITCODE -ne 0) { Fail "uv sync failed (exit $LASTEXITCODE)" }

    Write-Host "== [4/5] Building coglink-edge.exe (PyInstaller onefile, 3-6 minutes)" -ForegroundColor Cyan
    $env:COGLINK_BUILD_PLATFORM = "windows-x86_64"
    $env:COGLINK_EDGE_TOKEN = $EnrollToken
    & $buildCmd @buildPrefix tools/build.py --only edge
    if ($LASTEXITCODE -ne 0) { Fail "build.py failed (exit $LASTEXITCODE)" }
}

Write-Host "== [5/5] Assembling the double-click package" -ForegroundColor Cyan
$exe = Join-Path $Root "dist\coglink-edge.exe"
if (-not (Test-Path $exe)) { Fail "coglink-edge.exe not found in dist\" }

$stage = Join-Path $Root "dist\pkg-windows"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
$pkgName = "CogLink-Edge-$Version-windows-x86_64"
$pkg = Join-Path $stage $pkgName
New-Item -ItemType Directory -Force -Path (Join-Path $pkg "bin") | Out-Null

Copy-Item $exe (Join-Path $pkg "bin\coglink-edge.exe")

$edgeYaml = @"
version: 1
agent:
  name: "edge-windows"
  state_dir: "./state"
center:
  ws_url: "wss://REPLACE_HOST/ws/v1/edge"
  enroll_url: "REPLACE_CENTER"
  tls_verify: false
logging:
  level: "info"
  dir: "./logs"
"@
$edgeYaml = $edgeYaml.Replace("REPLACE_CENTER", $CenterUrl)
$edgeYaml = $edgeYaml.Replace("REPLACE_HOST", ([Uri]$CenterUrl).Authority)
Set-Content -Path (Join-Path $pkg "edge.yaml") -Value $edgeYaml -Encoding ASCII

$launcher = @"
@echo off
setlocal
cd /d "%~dp0"
title CogLink Edge
echo ============================================
echo  CogLink Edge - starting
echo ============================================
echo.
echo [1/2] Registering this device ...
bin\coglink-edge.exe enroll --config edge.yaml
if errorlevel 1 (
  echo.
  echo Registration FAILED. Send the message above back.
  pause
  exit /b 1
)
echo.
echo [2/2] Running. KEEP THIS WINDOW OPEN.
echo Device code is shown above. Center: $CenterUrl
echo.
bin\coglink-edge.exe run --config edge.yaml
echo.
echo Edge stopped. Press any key to close.
pause
"@
Set-Content -Path (Join-Path $pkg "start-edge.cmd") -Value $launcher -Encoding ASCII

# License files, if present in the repo
foreach ($name in @("LICENSE", "THIRD-PARTY-NOTICES.md")) {
    $src = Join-Path $Root $name
    if (Test-Path $src) { Copy-Item $src (Join-Path $pkg $name) }
}

$readme = Get-ChildItem -Path (Join-Path $Root "ops\windows") -Filter "EDGE-README*.txt" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($readme) { Copy-Item $readme.FullName (Join-Path $pkg "START-HERE.txt") }

Add-Type -AssemblyName System.IO.Compression.FileSystem
$outZip = Join-Path (Join-Path $Root "dist") "CogLink-Edge-$Version-windows-x86_64.zip"
if (Test-Path $outZip) { Remove-Item -Force $outZip }
[System.IO.Compression.ZipFile]::CreateFromDirectory($stage, $outZip)
Remove-Item -Recurse -Force $stage

$hash = (Get-FileHash $outZip -Algorithm MD5).Hash.ToLower()
Write-Host ""
Write-Host "== DONE" -ForegroundColor Green
Write-Host ("   {0}" -f $outZip)
Write-Host ("   {0:N1} MB  md5={1}" -f ((Get-Item $outZip).Length / 1MB), $hash)
Write-Host ""
Write-Host "   Next: unzip it and double-click the .cmd inside." -ForegroundColor Green
