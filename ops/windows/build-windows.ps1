# CogLink Windows build script (client + edge)
#
# Usage (from the repo root, or from the unzipped package root):
#   powershell -ExecutionPolicy Bypass -File .\build-windows.ps1 -EdgeCenterInfo <path>
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI by default,
# so non-ASCII text without a BOM turns into mojibake and breaks parsing.

param(
    [string]$EdgeCenterInfo,
    [switch]$EdgeCenterFromEnv,
    [string]$EdgeCenterVersion,
    [string]$PuttyDir,
    [switch]$EdgeOnly
)

$ErrorActionPreference = "Stop"

# Works both in the repo (ops\windows\) and at the package root.
$here = $PSScriptRoot
$Root = if (Test-Path (Join-Path $here "tools\build.py")) { $here } else { (Resolve-Path "$here\..\..").Path }
function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

Write-Host "== [1/3] Checking inputs" -ForegroundColor Cyan

if ($EdgeCenterFromEnv) {
    if ($EdgeCenterInfo) { Fail "Choose -EdgeCenterFromEnv or -EdgeCenterInfo." }
} else {
    if (-not $EdgeCenterInfo -or -not (Test-Path -LiteralPath $EdgeCenterInfo -PathType Leaf)) {
        Fail "Use -EdgeCenterFromEnv or pass a site file with -EdgeCenterInfo."
    }
    $EdgeCenterInfo = (Resolve-Path -LiteralPath $EdgeCenterInfo).Path
}
if (-not $PuttyDir) { $PuttyDir = Join-Path $Root "build\putty\win64" }
if (-not (Test-Path -LiteralPath $PuttyDir -PathType Container)) {
    Fail "-PuttyDir must point to the Windows PuTTY build directory."
}
$PuttyDir = (Resolve-Path -LiteralPath $PuttyDir).Path
if (-not $env:EDGE_ENROLL) { Fail "EDGE_ENROLL is required to build Edge." }
Set-Location $Root

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    Fail "uv not found. Install: powershell -c `"irm https://astral.sh/uv/install.ps1 | iex`" then reopen the terminal."
}
Write-Host "   uv $(uv --version)"

Write-Host "== [2/3] Syncing Python dependencies" -ForegroundColor Cyan
& uv sync --frozen --extra client --extra edge
if ($LASTEXITCODE -ne 0) { Fail "uv sync failed (exit $LASTEXITCODE)" }

Write-Host "== [3/3] Building Windows packages" -ForegroundColor Cyan
$edgeArgs = @(
    "--kind", "edge", "--platform", "windows-x86_64",
    "--putty-dir", $PuttyDir
)
if ($EdgeCenterFromEnv) { $edgeArgs += "--edge-center-from-env" }
else { $edgeArgs += @("--edge-center-info", $EdgeCenterInfo) }
if ($EdgeCenterVersion) { $edgeArgs += @("--edge-center-version", $EdgeCenterVersion) }
& uv run --frozen --no-sync python tools/make_bundle.py @edgeArgs
if ($LASTEXITCODE -ne 0) { Fail "Edge bundle failed (exit $LASTEXITCODE)" }

if (-not $EdgeOnly) {
    $env:COGLINK_BUILD_PLATFORM = "windows-x86_64"
    & uv run --frozen --no-sync python tools/build.py --only client
    if ($LASTEXITCODE -ne 0) { Fail "Client build failed (exit $LASTEXITCODE)" }
}

Write-Host ""
Write-Host "== Artifacts" -ForegroundColor Green
Get-ChildItem "$Root\dist\*.zip" -ErrorAction SilentlyContinue | ForEach-Object {
    $hash = (Get-FileHash $_.FullName -Algorithm MD5).Hash.ToLower()
    Write-Host ("   {0}  {1:N1} MB  md5={2}" -f $_.Name, ($_.Length / 1MB), $hash)
}

Write-Host ""
Write-Host "== Smoke test (does not need center)" -ForegroundColor Green
foreach ($name in @("coglink-client", "coglink-edge-console")) {
    if ($EdgeOnly -and $name -eq "coglink-client") { continue }
    $exe = Join-Path $Root "dist\$name.exe"
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { Fail "$exe not found" }
    $version = & $exe --version
    if ($LASTEXITCODE -ne 0) { Fail "$name --version failed (exit $LASTEXITCODE)" }
    Write-Host ("   {0} --version -> {1}" -f $name, $version)
}
Write-Host ""
Write-Host "Done. Send back the artifact list above." -ForegroundColor Green
