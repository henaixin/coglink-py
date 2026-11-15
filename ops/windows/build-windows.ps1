# CogLink Windows 构建脚本（edge + client）
#
# 用法（在仓库根目录的 PowerShell 里）：
#   powershell -ExecutionPolicy Bypass -File ops\windows\build-windows.ps1
#
# 它做四件事：
#   1. 检查 Python / uv / 依赖
#   2. 把 release.yaml 的 platforms 临时改成 windows-x86_64（备份后还原）
#   3. 跑 tools/build.py --only client --only edge
#   4. 校验产物，打印文件名与 MD5

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path "$PSScriptRoot\..\..").Path
Set-Location $Root

Write-Host "== 1/4 检查环境" -ForegroundColor Cyan
$py = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $py) { Write-Error "找不到 python。请先安装 Python 3.12（勾选 Add to PATH）。"; exit 1 }
$pyVersion = (& python -c "import sys; print('.'.join(map(str, sys.version_info[:2])))")
Write-Host "   Python $pyVersion"
if ($pyVersion -ne "3.12") { Write-Warning "本项目按 3.12 验证；其他版本可能能跑，但 PyInstaller 产物未验证。" }

$uv = (Get-Command uv -ErrorAction SilentlyContinue)
if (-not $uv) {
    Write-Error "找不到 uv。安装：powershell -c `"irm https://astral.sh/uv/install.ps1 | iex`""
    exit 1
}
Write-Host "   uv $(& uv --version)"

Write-Host "== 2/4 同步依赖（首次较慢，会下载 paddle 之外的运行期依赖）" -ForegroundColor Cyan
& uv sync --all-groups
if ($LASTEXITCODE -ne 0) { Write-Error "uv sync 失败"; exit 1 }

Write-Host "== 3/4 临时切换平台声明" -ForegroundColor Cyan
$yamlPath = Join-Path $Root "release.yaml"
$backup = "$yamlPath.bak"
Copy-Item $yamlPath $backup -Force
$content = Get-Content $yamlPath -Raw
$content = $content -replace "platforms:\s*\[linux-x86_64\]", "platforms: [windows-x86_64]"
Set-Content -Path $yamlPath -Value $content -NoNewline -Encoding UTF8
Write-Host "   已改为 windows-x86_64（原文件备份到 release.yaml.bak）"

try {
    Write-Host "== 4/4 构建 client 与 edge（PyInstaller onefile，约 3~6 分钟）" -ForegroundColor Cyan
    & uv run python tools/build.py --only client --only edge
    if ($LASTEXITCODE -ne 0) { throw "build.py 失败（退出码 $LASTEXITCODE）" }

    Write-Host "`n== 产物" -ForegroundColor Green
    Get-ChildItem "$Root\dist\*.zip" | ForEach-Object {
        $hash = (Get-FileHash $_.FullName -Algorithm MD5).Hash.ToLower()
        "  {0}  {1:N1} MB  md5={2}" -f $_.Name, ($_.Length / 1MB), $hash
    }

    Write-Host "`n== 冒烟测试（不依赖 center）" -ForegroundColor Green
    foreach ($name in @("coglink-client","coglink-edge")) {
        $exe = Join-Path $Root "dist\$name.exe"
        if (Test-Path $exe) { & $exe --version } else { Write-Warning "未找到 $exe" }
    }
} finally {
    Move-Item $backup $yamlPath -Force
    Write-Host "`n   已还原 release.yaml" -ForegroundColor DarkGray
}
