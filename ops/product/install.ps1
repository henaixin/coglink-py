# CogLink Client installer / upgrader (Windows).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 [-SkillsDir <path>]
#       [-McpTarget <name>] [-ForceConfig] [-NoSkills] [-NoMcp]
#
# The installer does not guess where an agent keeps its Skills or its MCP
# config. It installs the binary, the config and the state, runs a self-check
# and prints an "AGENT ACTION REQUIRED" block with the exact package paths.
# Copying Skills and merging the MCP entry is the agent's job.
#
# Steps:
#   1. read %USERPROFILE%\.coglink-client\install.json -> fresh | uptodate | upgrade
#   2. install bin\coglink-client.exe -> %LOCALAPPDATA%\CogLink\client\coglink-client.exe
#      (upgrade keeps the previous binary as .bak; if a coglink-client process
#       is running the replacement is skipped)
#   3. install client.yaml -> %USERPROFILE%\.config\coglink\client.yaml
#      (an existing config is kept unless -ForceConfig is given)
#   4. create .coglink-client\workspace and .coglink-client\logs
#   5. write %USERPROFILE%\.coglink-client\install.json
#   6. run "coglink-client doctor" with the new binary as a self-check
#   7. print the summary plus the AGENT ACTION REQUIRED block
#
# Explicit overrides (humans and CI only; both are OFF by default):
#   -SkillsDir <path>   copy the package Skills into <path>
#   -McpTarget <name>   write the coglink MCP entry for that agent client
#
# Exit code: 0 on success; non-zero on failure (raw error goes to stderr).
# ASCII only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI without a BOM.

[CmdletBinding()]
param(
    [string]$Workspace = "",
    [string]$SkillsDir = "",
    [string]$McpTarget = "",
    [switch]$ForceConfig,
    [switch]$NoSkills,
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

$stateDir = Join-Path $userProfile ".coglink-client"
$stateFile = Join-Path $stateDir "install.json"
# The workspace path is stored as an ABSOLUTE path in client.yaml so the runtime
# never has to guess; it reads the value and uses it as-is.
if ($Workspace) { $workspaceDir = $Workspace; $workspaceSource = "explicit" }
else { $workspaceDir = Join-Path $stateDir "workspace"; $workspaceSource = "default" }
New-Item -ItemType Directory -Force -Path $workspaceDir | Out-Null
if (Test-Path $configPath) {
    $yaml = Get-Content $configPath -Raw
    $pinned = [regex]::Replace($yaml, '(?m)^[ \t]*workspace:[ \t]*.*$', ('  workspace: "' + $workspaceDir.Replace('\\','/') + '"'))
    [System.IO.File]::WriteAllText($configPath, $pinned, (New-Object System.Text.UTF8Encoding($false)))
}
New-Item -ItemType Directory -Force -Path (Join-Path $stateDir "logs") | Out-Null
$libDir = Join-Path $localAppData "CogLink\client"
$binPath = Join-Path $libDir "coglink-client.exe"
$configDir = Join-Path $userProfile ".config\coglink"
$configPath = Join-Path $configDir "client.yaml"
if ($SkillsDir -and (-not [System.IO.Path]::IsPathRooted($SkillsDir))) {
    $SkillsDir = Join-Path (Get-Location).Path $SkillsDir
}

$binSrc = Join-Path $pkgDir "bin\coglink-client.exe"
$configSrc = Join-Path $pkgDir "client.yaml"
if (-not (Test-Path $binSrc)) { Fail "package is incomplete: bin\coglink-client.exe is missing" }
if (-not (Test-Path $configSrc)) { Fail "package is incomplete: client.yaml is missing" }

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

# ---- 2. install the binary, unless the old one is still running
# Replacing a running executable fails and can leave a half-written file.
# Skipping the replacement keeps the install usable; asking the agent to exit
# is the safest upgrade path.
if (-not (Test-Path $libDir)) { New-Item -ItemType Directory -Force -Path $libDir | Out-Null }
$runningCount = 0
try {
    $running = @(Get-Process -Name "coglink-client" -ErrorAction SilentlyContinue)
    $runningCount = $running.Count
} catch {
    $runningCount = 0
}
$binaryReplaced = $true
if ($runningCount -gt 0) {
    $binaryReplaced = $false
    Write-Output ("WARNING: coglink-client.exe is running ({0} processes); asking the agent to exit is the safest upgrade path" -f $runningCount)
} else {
    if (($mode -eq "upgrade") -and (Test-Path $binPath)) {
        Copy-Item -Path $binPath -Destination "$binPath.bak" -Force
    }
    Copy-Item -Path $binSrc -Destination $binPath -Force
}

# ---- 3. install the config (never clobber an existing one by default)
# The center deployment script writes credentials to client.yaml. The installer copies it as supplied.
if (-not (Test-Path $configDir)) { New-Item -ItemType Directory -Force -Path $configDir | Out-Null }
if ((Test-Path $configPath) -and (-not $ForceConfig)) {
    $configNote = "kept existing"
    # An existing config can keep the old endpoint or identity after an upgrade. Compare hashes
    # so the user can tell when the package config differs from the active config.
    $installedHash = (Get-FileHash -Algorithm SHA256 -Path $configPath).Hash
    $packageHash = (Get-FileHash -Algorithm SHA256 -Path $configSrc).Hash
    if ($installedHash -ne $packageHash) {
        Write-Output "WARNING: the package ships a different client.yaml, but the installed one was kept."
        Write-Output ("  installed: {0}" -f $configPath)
        Write-Output ("  package:   {0}" -f $configSrc)
        Write-Output "  Edit the installed file, or rerun with -ForceConfig to take the package one."
    }
} else {
    if (Test-Path $configPath) { $configNote = "overwritten" } else { $configNote = "installed" }
    Copy-Item -Path $configSrc -Destination $configPath -Force
}

# ---- 4. Skills: only when the caller explicitly asked for a directory
$skillsInstalled = $false
$skillCount = 0
$skillNames = @()
$skillsSrc = Join-Path $pkgDir "skills"
if ($SkillsDir -and (-not $NoSkills) -and (Test-Path $skillsSrc)) {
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
    $skillsInstalled = $true
}

# ---- 5. MCP: only when the caller explicitly named a target
# Each client's own config file must already exist: `install-mcp` never creates
# user-level client directories (MCPI-004). A failed target never aborts the
# install; it is reported on the `mcp` summary line and the install exits 0.
$mcpAttempted = $false
$mcpConfigured = $false
$mcpNote = ""
if ($McpTarget -and (-not $NoMcp)) {
    $mcpAttempted = $true
    $mcpResultDir = Join-Path $stateDir (".mcp-result." + $PID)
    if (Test-Path $mcpResultDir) { Remove-Item -Recurse -Force $mcpResultDir }
    New-Item -ItemType Directory -Force -Path $mcpResultDir | Out-Null
    $mcpRc = 0
    $mcpPreviousEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $mcpOut = @(& $binPath install-mcp --prefix $libDir --binary $binPath `
            --config $configPath --home $userProfile --target $McpTarget `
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
        $mcpConfigured = $true
        $mcpNote = "$McpTarget configured"
    } else {
        if (-not $mcpStatus) { $mcpStatus = "exit $mcpRc" }
        if (-not $mcpReason) { $mcpReason = $mcpStatus }
        $mcpNote = "$McpTarget FAILED ($mcpReason)"
    }
}

# ---- 6. record the install state
$stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
$stateObject = [ordered]@{
    version         = $PkgVersion
    installed_at    = $stamp
    binary          = $binPath
    config          = $configPath
    binary_replaced = $binaryReplaced
}
if ($skillsInstalled) {
    $stateObject["skills_dir"] = $SkillsDir
    $stateObject["skills"] = @($skillNames)
}
$stateObject | ConvertTo-Json | Set-Content -Path $stateFile -Encoding UTF8

# ---- 7. self-check with the installed binary
# Run inside the state dir so the relative state_dir/workspace from client.yaml
# land in one stable place instead of the unpack directory.
$mcpToolCount = "17"
if (Test-Path $binPath) {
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
        [Console]::Error.WriteLine("install: status FAILED; binary/config are in place, fix the error above and rerun")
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
    if ($toolsLine) {
        $selfCheck = "$toolsLine / $lastLine"
        $mcpToolMatch = [regex]::Match($toolsLine, "\d+")
        if ($mcpToolMatch.Success) { $mcpToolCount = $mcpToolMatch.Value }
    } else {
        $selfCheck = $lastLine
    }
} else {
    $selfCheck = "skipped (binary not replaced)"
}

# ---- 8. summary
$status = "OK"
if (-not $binaryReplaced) { $status = "PARTIAL (binary not replaced)" }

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
if ($skillsInstalled) {
    Write-Line "skills" ("{0} -> {1}" -f $skillCount, (Show-Path $SkillsDir))
}
if ($mcpAttempted) {
    Write-Line "mcp" $mcpNote
}
Write-Line "state" (Show-Path $stateFile)
Write-Line "self-check" $selfCheck
Write-Line "status" $status

# Enumerate what the agent still has to place. The installer never copies
# into an agent directory unless asked, so this block is the hand-off.
$skillFolders = @()
$sharedDocs = $false
if (Test-Path $skillsSrc) {
    foreach ($dir in (Get-ChildItem -Path $skillsSrc -Directory | Sort-Object Name)) {
        if (Test-Path (Join-Path $dir.FullName "SKILL.md")) {
            $skillFolders += $dir.Name
        } elseif ($dir.Name -eq "_shared") {
            $sharedDocs = $true
        }
    }
}

Write-Output ""
Write-Output "  AGENT ACTION REQUIRED"
if ($workspaceSource -eq "default") {
    Write-Output ("  0) workspace defaulted to " + $workspaceDir)
    Write-Output "     rerun with -Workspace <absolute path> to choose another location"
}
$step = 0
if ((-not $skillsInstalled) -and ($skillFolders.Count -gt 0)) {
    $step = $step + 1
    Write-Output ("  {0}) copy these {1} skill folders into YOUR skills directory:" -f $step, $skillFolders.Count)
    foreach ($name in $skillFolders) {
        Write-Output ("       {0}" -f (Join-Path $skillsSrc $name))
    }
    if ($sharedDocs) {
        Write-Output "     (+ _shared, if your loader reads shared docs)"
    }
}
$mcpEntry = Join-Path $pkgDir "mcp\coglink.mcp.json"
if ((-not $mcpConfigured) -and (Test-Path $mcpEntry)) {
    $step = $step + 1
    Write-Output ("  {0}) merge this entry into YOUR MCP config:" -f $step)
    Write-Output ("       {0}" -f $mcpEntry)
    Write-Output "     command:"
    Write-Output ("       {0} mcp" -f $binPath)
}
$step = $step + 1
Write-Output ("  {0}) restart the agent so the {1} tools and the skills load" -f $step, $mcpToolCount)
exit 0
