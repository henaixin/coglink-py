# Install this skill into an agent's skills directory (default: %USERPROFILE%\.claude\skills)
param([string]$Target = (Join-Path $env:USERPROFILE ".claude\skills"))
$Src = Split-Path -Parent $MyInvocation.MyCommand.Path
$Dest = Join-Path $Target "coglink-center-admin"
New-Item -ItemType Directory -Force -Path $Target | Out-Null
if (Test-Path $Dest) { Remove-Item -Recurse -Force $Dest }
Copy-Item -Recurse -Force $Src $Dest
Write-Host "installed to $Dest"
Write-Host "next: cd `"$Dest`"; .\scripts\admin.ps1 login"
