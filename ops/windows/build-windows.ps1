# CogLink Windows build script (client + edge)
#
# Usage (from the repo root, or from the unzipped package root):
#   powershell -ExecutionPolicy Bypass -File .\build-windows.ps1
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI by default,
# so non-ASCII text without a BOM turns into mojibake and breaks parsing.

$ErrorActionPreference = "Stop"

# Works both in the repo (ops\windows\) and at the package root.
$here = $PSScriptRoot
$Root = if (Test-Path (Join-Path $here "tools\build.py")) { $here } else { (Resolve-Path "$here\..\..").Path }
Set-Location $Root

function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

Write-Host "== [1/4] Checking environment" -ForegroundColor Cyan

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { Fail "python not found. Install Python 3.12 and tick 'Add python.exe to PATH'." }
$pyVersion = (& python -c "import sys; print('.'.join(map(str, sys.version_info[:2])))").Trim()
Write-Host "   Python $pyVersion"
if ($pyVersion -ne "3.12") {
    Write-Host "   WARNING: this project is verified on 3.12 only; $pyVersion may fail." -ForegroundColor Yellow
}

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    Fail "uv not found. Install: powershell -c `"irm https://astral.sh/uv/install.ps1 | iex`" then reopen the terminal."
}
Write-Host "   uv $(uv --version)"

Write-Host "== [2/4] uv sync --all-groups (first run: 3-8 minutes)" -ForegroundColor Cyan
& uv sync --all-groups
if ($LASTEXITCODE -ne 0) { Fail "uv sync failed (exit $LASTEXITCODE)" }

Write-Host "== [3/4] Switching platform declaration to windows-x86_64" -ForegroundColor Cyan
$yamlPath = Join-Path $Root "release.yaml"
$backup = "$yamlPath.bak"
Copy-Item $yamlPath $backup -Force
$content = Get-Content $yamlPath -Raw
$content = $content -replace "platforms:\s*\[linux-x86_64\]", "platforms: [windows-x86_64]"
# Write WITHOUT BOM: PowerShell 5.1 -Encoding UTF8 adds one, and PyYAML chokes on it.
[System.IO.File]::WriteAllText($yamlPath, $content, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "   release.yaml patched (backup: release.yaml.bak)"

try {
    Write-Host "== [4/4] Building client + edge (PyInstaller onefile, 3-6 minutes)" -ForegroundColor Cyan
    & uv run python tools/build.py --only client --only edge
    if ($LASTEXITCODE -ne 0) { Fail "build.py failed (exit $LASTEXITCODE)" }

    Write-Host ""
    Write-Host "== Artifacts" -ForegroundColor Green
    Get-ChildItem "$Root\dist\*.zip" -ErrorAction SilentlyContinue | ForEach-Object {
        $hash = (Get-FileHash $_.FullName -Algorithm MD5).Hash.ToLower()
        Write-Host ("   {0}  {1:N1} MB  md5={2}" -f $_.Name, ($_.Length / 1MB), $hash)
    }

    Write-Host ""
    Write-Host "== Smoke test (does not need center)" -ForegroundColor Green
    foreach ($name in @("coglink-client", "coglink-edge")) {
        $exe = Join-Path $Root "dist\$name.exe"
        if (Test-Path $exe) {
            Write-Host ("   {0} --version -> {1}" -f $name, (& $exe --version))
        } else {
            Write-Host "   WARNING: $exe not found" -ForegroundColor Yellow
        }
    }
    Write-Host ""
    Write-Host "Done. Send back the artifact list above." -ForegroundColor Green
} finally {
    Move-Item $backup $yamlPath -Force
    Write-Host "   release.yaml restored" -ForegroundColor DarkGray
}
