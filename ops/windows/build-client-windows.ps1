# Thin entry: locate Python, hand everything to tools\make_bundle.py. ASCII only.
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$root = if (Test-Path (Join-Path $here "tools\make_bundle.py")) { $here } else { Split-Path (Split-Path $here -Parent) -Parent }
Set-Location $root
$cmd = if (Get-Command uv -ErrorAction SilentlyContinue) { "uv" } else { "python" }
$prefix = if ($cmd -eq "uv") { @("run", "python") } else { @() }
& $cmd @prefix tools\make_bundle.py --kind client --platform windows-x86_64 @args
exit $LASTEXITCODE
