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
