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
# Each client's own config file must already exist: `install-mcp` never creates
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
