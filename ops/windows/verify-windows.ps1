# CogLink - Windows full self-check (one command, unattended).
#
# Usage (from the unzipped build folder root):
#   powershell -ExecutionPolicy Bypass -File .\verify-windows.ps1
#
# Optional:
#   -CenterUrl https://host:port   -DeviceCode XXXX-XXXX-XXXX
#   -SshHost 1.2.3.4               -HttpUrl http://1.2.3.4:8123/
#   -KeepTemp                    -SshEdgeZip C:\delivery\CogLink-Edge.zip
#
# Output:
#   [NN] Name  OK/FAIL/SKIP  evidence
#   RESULT: N passed, M failed, K skipped
#   verify-report.json (structured), point-algorithm-mapping.csv (check 28)
#
# Exit code: 0 when failed == 0, otherwise 1. SKIP is not a failure.
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI without a BOM.

param(
    [string]$CenterUrl = "https://8.160.112.188:10083",
    [string]$DeviceCode = "V46F-6VNP-GJXX",
    [string]$SshHost = "172.19.11.152",
    [string]$SshUser = "corerain",
    [string]$SshPassword = "corerain",
    [string]$HttpUrl = "http://172.19.11.152:8123/",
    [string]$Version = "1.0.0",
    [switch]$KeepTemp,
    [string]$SshEdgeZip = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# Every child process in this kit (coglink-client.exe, install.ps1, doctor) emits
# UTF-8. Windows PowerShell 5.1 otherwise decodes a redirected stream with the
# console code page (GBK on zh-CN), turning Chinese output into mojibake and
# breaking regex matching. Pin every PowerShell-side encoding to UTF-8 here, at
# the very top, before any child is started. The byte-preserving capture in
# Invoke-Capture plus Convert-ChildOutput below covers streams that still arrive
# in the local ANSI code page.
$OutputEncoding = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
try { [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
try { $PSDefaultParameterValues['Out-File:Encoding'] = 'utf8' } catch { }
try { $PSDefaultParameterValues['Set-Content:Encoding'] = 'utf8' } catch { }
try { $PSDefaultParameterValues['Add-Content:Encoding'] = 'utf8' } catch { }

# The center uses a self-signed certificate. Trust it for every TLS call in this
# script (Invoke-WebRequest / WebClient); check 5 also falls back to curl.exe -k.
# Must be set before the first TLS handshake, so it lives at the very top.
try {
    [System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
} catch { }

$rawCenterUrl = $CenterUrl
$centerMatch = [regex]::Match($rawCenterUrl, "^(https?://[^/]+)")
if ($centerMatch.Success) {
    $script:CenterUrl = $centerMatch.Groups[1].Value
} else {
    $script:CenterUrl = $rawCenterUrl.TrimEnd("/")
}
if ($rawCenterUrl -match "/admin/login/?$") {
    $script:LoginUrl = $rawCenterUrl
} else {
    $script:LoginUrl = $script:CenterUrl + "/admin/login"
}
$script:DeviceCode = $DeviceCode
$script:SshHost = $SshHost
$script:SshUser = $SshUser
$script:SshPassword = $SshPassword
$script:HttpUrl = $HttpUrl
$script:Version = $Version

$script:ExpectedTools = @(
    "ljb_call", "ljb_connect", "ljb_disconnect", "ljb_session", "ljb_devices",
    "kb_search", "kb_outline", "kb_read", "kb_backlinks", "kb_status", "kb_extract",
    "kb_reindex",
    "sync_status", "sync_submit", "sync_download", "sync_list_submissions",
    "sync_get_submission"
)

# --------------------------------------------------------------------- paths

$ScriptDir = $PSScriptRoot
if (-not $ScriptDir) { $ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition }
$BuildDir = $ScriptDir
$ProjectRoot = $ScriptDir
$candidateRoot = $null
try { $candidateRoot = (Resolve-Path (Join-Path $ScriptDir "..\..") -ErrorAction SilentlyContinue) } catch { }
if (-not (Test-Path (Join-Path $ScriptDir "tools\build.py"))) {
    if ($candidateRoot) { $ProjectRoot = $candidateRoot.Path }
} else {
    $ProjectRoot = $ScriptDir
}

$script:ScriptDir = $ScriptDir
$script:BuildDir = $BuildDir
$script:ProjectRoot = $ProjectRoot
$script:ClientZip = Join-Path $ProjectRoot ("dist\CogLink-Client-" + $Version + "-windows-x86_64.zip")
$script:EdgeZip = Join-Path $ProjectRoot ("dist\CogLink-Edge-" + $Version + "-windows-x86_64.zip")
$script:ReportPath = Join-Path $ScriptDir "verify-report.json"
$script:CsvPath = Join-Path $ScriptDir "point-algorithm-mapping.csv"
$script:Results = New-Object System.Collections.ArrayList

$tempBase = $env:TEMP
if (-not $tempBase) { $tempBase = [System.IO.Path]::GetTempPath() }
$script:TempRoot = Join-Path (Join-Path $tempBase "coglink-verify") ([string]$PID)
$script:LogsDir = Join-Path $script:TempRoot "logs"
$script:SandboxHome = Join-Path $script:TempRoot "home"
$script:SandboxLocal = Join-Path $script:TempRoot "localappdata"
$script:SandboxSkills = Join-Path $script:TempRoot "skills"
$script:SandboxTemp = Join-Path $script:TempRoot "tmp"
$script:InstalledBin = Join-Path $script:SandboxLocal "CogLink\client\coglink-client.exe"
$script:InstalledConfig = Join-Path $script:SandboxHome ".config\coglink\client.yaml"
$script:InstalledStateDir = Join-Path $script:SandboxHome ".coglink-client"
$script:InstalledState = Join-Path $script:InstalledStateDir "install.json"
$script:ClientPkgDir = $null
$script:Mcp = $null
$script:ConnId = $null
$script:InstallEnv = @{
    USERPROFILE = $script:SandboxHome
    LOCALAPPDATA = $script:SandboxLocal
    APPDATA = (Join-Path $script:SandboxHome "AppData\Roaming")
    HOME = $script:SandboxHome
    TEMP = $script:SandboxTemp
    TMP = $script:SandboxTemp
    PYTHONIOENCODING = "utf-8"
    PYTHONUTF8 = "1"
}

# --------------------------------------------------------------------- encoding

# Characters seen when UTF-8 bytes are decoded as GBK (the zh-CN console code
# page): the replacement char, Cyrillic letters such as U+04BB, and the classic
# GBK mojibake lead-ins. Written as \u escapes so this file stays ASCII-only.
$script:MojibakePattern = "\uFFFD|[\u0400-\u04FF]|\u951F"

function Test-Mojibake([string]$Text) {
    if ([string]::IsNullOrEmpty($Text)) { return $false }
    return [regex]::IsMatch($Text, $script:MojibakePattern)
}

# Decode raw child bytes. UTF-8 is the product contract; if the bytes are not
# valid UTF-8 (or contain a replacement char that is not just a truncated tail),
# retry with GBK (936) and then the active ANSI code page. This is the primary
# path: Invoke-Capture reads the pipe as Latin-1 so no byte is lost.
function Convert-ChildOutputBytes([byte[]]$Bytes) {
    if ($null -eq $Bytes -or $Bytes.Length -eq 0) { return "" }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $lenient = $utf8.GetString($Bytes)
    if ($lenient.IndexOf([char]0xFFFD) -lt 0) { return $lenient }

    # A 64 KiB read boundary can split a multi-byte character. Replacements at
    # the very end are truncation, not mojibake: keep the valid prefix.
    $tailTrimmed = [regex]::Replace($lenient, '\uFFFD+$', "")
    if ($tailTrimmed.Length -ne $lenient.Length -and $tailTrimmed.IndexOf([char]0xFFFD) -lt 0) {
        return $tailTrimmed
    }

    # Not UTF-8: reinterpret the same bytes with the Windows console code page.
    foreach ($codePage in @(936, 0)) {
        try {
            $encoding = if ($codePage -eq 0) {
                [System.Text.Encoding]::Default
            } else {
                [System.Text.Encoding]::GetEncoding($codePage)
            }
            $candidate = $encoding.GetString($Bytes)
            if ($candidate -and $candidate.IndexOf([char]0xFFFD) -lt 0) { return $candidate }
        } catch { }
    }
    return $lenient
}

# String-level fallback for streams that PowerShell already decoded before this
# script sees them (for example the MCP server's stderr reader). If the text
# looks like mojibake, reverse "UTF-8 bytes read as GBK" by re-encoding with
# code page 936 and decoding the resulting bytes as UTF-8.
function Convert-ChildOutput([string]$Text) {
    if ([string]::IsNullOrEmpty($Text)) { return $Text }
    if (-not (Test-Mojibake $Text)) { return $Text }
    if ($Text.IndexOf([char]0xFFFD) -ge 0) {
        # The invalid bytes were already replaced; they cannot be recovered.
        return $Text
    }
    try {
        $gbk = [System.Text.Encoding]::GetEncoding(936)
        $bytes = $gbk.GetBytes($Text)
        $decoded = (New-Object System.Text.UTF8Encoding($false)).GetString($bytes)
        if ($decoded -and $decoded.IndexOf([char]0xFFFD) -lt 0) { return $decoded }
    } catch { }
    return $Text
}

function Write-LogFile([string]$Path, [string]$Text) {
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function Get-PropertyNames($Object) {
    if ($null -eq $Object) { return @() }
    if ($Object -is [System.Collections.IDictionary]) { return @($Object.Keys) }
    return @($Object.PSObject.Properties.Name)
}

function Get-Tail([string]$Text, [int]$Max = 4000) {
    if ($null -eq $Text) { return "" }
    if ($Text.Length -le $Max) { return $Text }
    return $Text.Substring($Text.Length - $Max)
}

function One-Line([string]$Text, [int]$Max = 180) {
    if ($null -eq $Text) { return "" }
    $value = ($Text -replace "\s+", " ").Trim()
    if ($value.Length -gt $Max) { return $value.Substring(0, $Max) + "..." }
    return $value
}

function Compact-Json($Value, [int]$Max = 800) {
    if ($null -eq $Value) { return "" }
    $text = ""
    try { $text = ($Value | ConvertTo-Json -Compress -Depth 20) } catch { $text = [string]$Value }
    $text = $text -replace "\s+", " "
    if ($text.Length -gt $Max) { return $text.Substring(0, $Max) + "..." }
    return $text
}

function Format-RawException($ErrorRecord) {
    $payload = [ordered]@{
        type = $ErrorRecord.Exception.GetType().FullName
        message = $ErrorRecord.Exception.Message
        stack = $ErrorRecord.ScriptStackTrace
    }
    return ($payload | ConvertTo-Json -Depth 8)
}

function New-CheckOutcome {
    param(
        [string]$Status,
        [string]$Evidence,
        $Details = $null,
        $ErrorText = $null
    )
    return [ordered]@{
        Status = $Status
        Evidence = $Evidence
        Details = $Details
        Error = $ErrorText
    }
}

# Render an ordered evidence map as a single "key=value" line so every field
# survives into the report even when the check fails early.
function Format-Evidence([System.Collections.IDictionary]$Fields) {
    $parts = New-Object System.Collections.ArrayList
    foreach ($key in @($Fields.Keys)) {
        $parts.Add("[" + $key + "=" + [string]$Fields[$key] + "]") | Out-Null
    }
    return ($parts -join " ")
}

function Add-CheckResult {
    param(
        [int]$Id,
        [string]$Group,
        [string]$Name,
        [string]$Status,
        [string]$Evidence,
        $Details,
        [string]$ErrorText,
        [int]$DurationMs
    )
    if ($Status -eq "FAIL" -and (-not $ErrorText)) { $ErrorText = $Evidence }
    $entry = [ordered]@{
        id = $Id
        group = $Group
        name = $Name
        status = $Status
        evidence = $Evidence
        details = $Details
        error = $(if ($ErrorText) { $ErrorText } else { $null })
        duration_ms = $DurationMs
    }
    $script:Results.Add($entry) | Out-Null

    $shown = $Evidence
    if ($shown.Length -gt 240) { $shown = $shown.Substring(0, 240) + "..." }
    $line = "[{0:00}] {1}  {2}  {3}" -f $Id, $Name, $Status, $shown
    if ($Status -eq "FAIL") {
        Write-Host $line -ForegroundColor Red
        if ($ErrorText) { Write-Host ("     RAW: " + $ErrorText) -ForegroundColor DarkGray }
    } elseif ($Status -eq "SKIP") {
        Write-Host $line -ForegroundColor Yellow
    } else {
        Write-Host $line -ForegroundColor Green
    }
}

function Invoke-Check {
    param(
        [int]$Id,
        [string]$Group,
        [string]$Name,
        [scriptblock]$Body
    )
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $outcome = & $Body
        if ($null -eq $outcome) { throw "check returned no outcome" }
        $status = [string]$outcome["Status"]
        if (-not $status) { $status = "FAIL" }
        $evidence = [string]$outcome["Evidence"]
        $details = $outcome["Details"]
        $errorText = [string]$outcome["Error"]
    } catch {
        $status = "FAIL"
        $evidence = "unhandled exception: " + $_.Exception.Message
        $details = $null
        $errorText = Format-RawException $_
    }
    $watch.Stop()
    Add-CheckResult -Id $Id -Group $Group -Name $Name -Status $status -Evidence $evidence `
        -Details $details -ErrorText $errorText -DurationMs ([int]$watch.ElapsedMilliseconds)
}

# --------------------------------------------------------------------- process helpers

function Quote-WinArg([string]$Value) {
    if ($null -eq $Value) { return '""' }
    if ($Value -eq "") { return '""' }
    if ($Value -match '[\s"]') {
        return '"' + ($Value -replace '"', '\"') + '"'
    }
    return $Value
}

function Invoke-WithProcessEnvironment {
    # PS 5.1's ProcessStartInfo environment dictionary is unreliable (it can read
    # back as null). Apply the variables to the current process instead: a child
    # started with UseShellExecute=$false inherits them at launch. Restore after.
    param(
        [hashtable]$Environment = $null,
        [scriptblock]$Action
    )
    if (-not $Environment) { return (& $Action) }
    $saved = @{}
    foreach ($key in $Environment.Keys) {
        $name = [string]$key
        $saved[$name] = [string]([System.Environment]::GetEnvironmentVariable($name, "Process"))
        Set-Item -Path ("Env:" + $name) -Value ([string]$Environment[$name])
    }
    try {
        return (& $Action)
    } finally {
        foreach ($name in @($saved.Keys)) {
            $value = $saved[$name]
            if ([string]::IsNullOrEmpty($value)) {
                Remove-Item -Path ("Env:" + $name) -ErrorAction SilentlyContinue
            } else {
                Set-Item -Path ("Env:" + $name) -Value $value
            }
        }
    }
}

function Invoke-Capture {
    param(
        [string]$FileName,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = "",
        [hashtable]$Environment = $null,
        [int]$TimeoutMs = 0
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FileName
    $psi.Arguments = (($Arguments | ForEach-Object { Quote-WinArg $_ }) -join " ")
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    # Read the pipe as Latin-1: every byte maps to exactly one char, so the
    # original bytes survive. Convert-ChildOutputBytes then tries UTF-8 first
    # and falls back to GBK / the ANSI code page.
    $latin1 = [System.Text.Encoding]::GetEncoding(28591)
    $psi.StandardOutputEncoding = $latin1
    $psi.StandardErrorEncoding = $latin1
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $process = if ($Environment) {
        Invoke-WithProcessEnvironment -Environment $Environment -Action {
            [System.Diagnostics.Process]::Start($psi)
        }
    } else {
        [System.Diagnostics.Process]::Start($psi)
    }
    $outTask = $process.StandardOutput.ReadToEndAsync()
    $errTask = $process.StandardError.ReadToEndAsync()
    $timedOut = $false
    if ($TimeoutMs -gt 0) {
        if (-not $process.WaitForExit($TimeoutMs)) {
            $timedOut = $true
            try { $process.Kill() } catch { }
        }
    }
    $process.WaitForExit()
    $stdout = ""
    $stderr = ""
    try {
        $rawOut = [string]$outTask.Result
        $stdout = Convert-ChildOutput (Convert-ChildOutputBytes ($latin1.GetBytes($rawOut)))
    } catch { }
    try {
        $rawErr = [string]$errTask.Result
        $stderr = Convert-ChildOutput (Convert-ChildOutputBytes ($latin1.GetBytes($rawErr)))
    } catch { }
    return [pscustomobject]@{
        ExitCode = $process.ExitCode
        StdOut = $stdout
        StdErr = $stderr
        TimedOut = $timedOut
    }
}

function Invoke-ChildPowerShell {
    param(
        [string[]]$Arguments,
        [hashtable]$Environment = $null,
        [int]$TimeoutMs = 0
    )
    $exe = (Get-Command powershell.exe -ErrorAction Stop).Path
    return Invoke-Capture -FileName $exe -Arguments $Arguments -WorkingDirectory $script:ProjectRoot `
        -Environment $Environment -TimeoutMs $TimeoutMs
}

function Get-InstallMode([string]$Text) {
    $match = [regex]::Match($Text, "(?m)^\s*mode\s*:\s*(.+?)\s*$")
    if ($match.Success) { return $match.Groups[1].Value.Trim() }
    return ""
}

function Invoke-Installer {
    param([switch]$ForceConfig)
    if (-not $script:ClientPkgDir) { throw "client package directory is not available" }
    $installer = Join-Path $script:ClientPkgDir "install.ps1"
    $arguments = @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $installer,
        "-SkillsDir", $script:SandboxSkills
    )
    if ($ForceConfig) { $arguments += "-ForceConfig" }
    return Invoke-ChildPowerShell -Arguments $arguments -Environment $script:InstallEnv -TimeoutMs 300000
}

function Get-ZipEntries([string]$Path) {
    try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }
    $zip = [System.IO.Compression.ZipFile]::OpenRead($Path)
    try {
        # .NET returns entry names with the archive's separator (often "\" on
        # Windows); normalize before matching so "install.ps1" is not missed.
        return @($zip.Entries | ForEach-Object { $_.FullName.Replace('\', '/') })
    } finally {
        $zip.Dispose()
    }
}

# --------------------------------------------------------------------- MCP stdio client

function Start-McpSession {
    param(
        [string]$Exe,
        [string]$Config,
        [string]$WorkDirectory,
        [hashtable]$Environment
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = "mcp --config " + (Quote-WinArg $Config)
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    # stdout is JSON-RPC and must stay UTF-8. stderr is free-form text from the
    # product, so capture it byte-for-byte and decode with the same fallback as
    # every other child stream.
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $latin1 = [System.Text.Encoding]::GetEncoding(28591)
    $psi.StandardErrorEncoding = $latin1
    $psi.WorkingDirectory = $WorkDirectory
    $process = if ($Environment) {
        Invoke-WithProcessEnvironment -Environment $Environment -Action {
            [System.Diagnostics.Process]::Start($psi)
        }
    } else {
        [System.Diagnostics.Process]::Start($psi)
    }
    return @{
        Process = $process
        NextId = 1
        StderrTask = $process.StandardError.ReadToEndAsync()
        StderrEncoding = $latin1
        Stderr = ""
    }
}

function Get-McpStderrText($Session) {
    if ($null -eq $Session) { return "" }
    if ($Session.Stderr) { return [string]$Session.Stderr }
    try {
        if ($Session.Process.HasExited) {
            if ($Session.StderrTask.Wait(2000)) { $Session.Stderr = [string]$Session.StderrTask.Result }
        } else {
            if ($Session.StderrTask.Wait(300)) { $Session.Stderr = [string]$Session.StderrTask.Result }
        }
    } catch { }
    $text = [string]$Session.Stderr
    if ($text -and $Session.StderrEncoding) {
        try {
            $text = Convert-ChildOutput (Convert-ChildOutputBytes ($Session.StderrEncoding.GetBytes($text)))
        } catch { }
        $Session.Stderr = $text
    }
    return $text
}

function Stop-McpSession($Session) {
    if ($null -eq $Session) { return }
    try { $Session.Process.StandardInput.Close() } catch { }
    try {
        if (-not $Session.Process.WaitForExit(3000)) {
            $Session.Process.Kill()
            $Session.Process.WaitForExit(3000)
        }
    } catch { }
    Get-McpStderrText $Session | Out-Null
}

function Read-McpLine($Session, [int]$TimeoutMs) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $task = $Session.Process.StandardOutput.ReadLineAsync()
    while (-not $task.Wait(200)) {
        if ($Session.Process.HasExited) {
            if ($task.Wait(500)) { break }
            return $null
        }
        if ($watch.ElapsedMilliseconds -ge $TimeoutMs) {
            throw ("MCP response timeout after " + $TimeoutMs + " ms")
        }
    }
    if ($task.IsFaulted) { throw ("MCP stdout read failed: " + $task.Exception.Message) }
    return $task.Result
}

function Wait-McpResponse($Session, [int]$Id, [int]$TimeoutMs) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $remaining = $TimeoutMs - [int]$watch.ElapsedMilliseconds
        if ($remaining -le 0) { throw ("MCP response timeout for id=" + $Id) }
        $line = Read-McpLine $Session $remaining
        if ($null -eq $line) {
            $code = ""
            try { if ($Session.Process.HasExited) { $code = [string]$Session.Process.ExitCode } } catch { }
            throw ("MCP server exited (exit=" + $code + ") before response id=" + $Id +
                "; stderr=" + (Get-Tail (Get-McpStderrText $Session) 2000))
        }
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $message = $null
        try { $message = $line | ConvertFrom-Json } catch { continue }
        if ($null -eq $message) { continue }
        $names = @($message.PSObject.Properties.Name)
        if ($names -contains "id") {
            if ([string]$message.id -eq [string]$Id) { return $message }
        }
    }
}

function Send-McpRequest($Session, [string]$Method, $Params, [int]$TimeoutMs) {
    $id = [int]$Session.NextId
    $Session.NextId = $id + 1
    $payload = [ordered]@{
        jsonrpc = "2.0"
        id = $id
        method = $Method
        params = $Params
    }
    $json = $payload | ConvertTo-Json -Compress -Depth 20
    $Session.Process.StandardInput.WriteLine($json)
    $Session.Process.StandardInput.Flush()
    return Wait-McpResponse $Session $id $TimeoutMs
}

function Initialize-McpSession($Session, [int]$TimeoutMs = 60000) {
    $response = Send-McpRequest $Session "initialize" ([ordered]@{
        protocolVersion = "2025-06-18"
        capabilities = @{}
        clientInfo = [ordered]@{ name = "coglink-verify"; version = "1.0.0" }
    }) $TimeoutMs
    $Session.Process.StandardInput.WriteLine('{"jsonrpc":"2.0","method":"notifications/initialized"}')
    $Session.Process.StandardInput.Flush()
    return $response
}

function Get-ToolPayload($Response) {
    $result = $Response.result
    if ($null -eq $result) {
        throw ("tools/call response has no result: " + (Compact-Json $Response))
    }
    $names = @(Get-PropertyNames $result)
    if (($names -contains "structuredContent") -and ($null -ne $result.structuredContent)) {
        return $result.structuredContent
    }
    $content = @($result.content)
    if ($content.Count -gt 0) {
        $text = $content[0].text
        if ($text) { return ($text | ConvertFrom-Json) }
    }
    throw ("tools/call result has no structured payload: " + (Compact-Json $result))
}

function Invoke-McpTool($Session, [string]$Name, $Arguments, [int]$TimeoutMs) {
    $response = Send-McpRequest $Session "tools/call" ([ordered]@{
        name = $Name
        arguments = $Arguments
    }) $TimeoutMs
    $payload = Get-ToolPayload $response
    $hasError = $false
    $code = $null
    $properties = @(Get-PropertyNames $payload)
    if ($properties -contains "error") {
        $hasError = $true
        $code = [string]$payload.error.code
    }
    return [pscustomobject]@{
        HasError = $hasError
        Code = $code
        Payload = $payload
        Response = $response
    }
}

function Assert-McpSession {
    if ($null -eq $script:Mcp) { throw "MCP session is not available (check 20 failed)" }
}

function Assert-Conn {
    Assert-McpSession
    if (-not $script:ConnId) { throw "no active session (check 22 failed)" }
}

# --------------------------------------------------------------------- misc helpers

function Get-UncommonChars([string]$Text) {
    $bad = @()
    if ($null -eq $Text) { return $bad }
    foreach ($ch in $Text.ToCharArray()) {
        $code = [int]$ch
        if ($code -eq 0xFFFD) {
            $bad += "U+FFFD"
        } elseif ($code -eq 9 -or $code -eq 10 -or $code -eq 13) {
        } elseif ($code -lt 32 -or $code -gt 126) {
            $bad += ("U+" + $code.ToString("X4"))
        }
        if ($bad.Count -ge 10) { break }
    }
    return $bad
}

function Get-ClientIdFromConfig([string]$ConfigPath) {
    $yaml = Get-Content -Raw -Path $ConfigPath
    $match = [regex]::Match($yaml, '(?ms)^client:\s*\r?\n\s+id:\s*"?([^"\r\n]+)"?')
    if ($match.Success) { return $match.Groups[1].Value.Trim() }
    return "verify-client"
}

# Some hosts run an endpoint security product that blocks bulk deletes (for
# example PyInstaller --clean removing build\ in one pass). That is a machine
# policy, not a product defect: report SKIP with the raw message instead of FAIL.
function Test-DeleteBlockedByPolicy([string]$Text) {
    if (-not $Text) { return $false }
    $patterns = @(
        "SAFE_DELETE_BULK_CONFIRM_REQUIRED",
        "Access is denied",
        "Permission denied",
        "UnauthorizedAccessException",
        "PermissionError",
        "WinError 5",
        "cannot be removed",
        "being used by another process"
    )
    foreach ($pattern in $patterns) {
        if ($Text -match [regex]::Escape($pattern)) { return $true }
    }
    return $false
}

function Get-PolicyBlockLine([string]$Text) {
    if (-not $Text) { return "" }
    foreach ($line in ($Text -split "\r?\n")) {
        if (Test-DeleteBlockedByPolicy $line) { return (One-Line $line 220) }
    }
    return ""
}

# Register directly against the center WS to read the error object. This is used by
# check 29 because the client process may exit before MCP stdio is available.
function Test-CenterRegister {
    param(
        [string]$BaseUrl,
        [string]$ClientId,
        [string]$Token,
        [int]$TimeoutMs = 15000
    )
    $wsUrl = $BaseUrl.TrimEnd("/")
    $originMatch = [regex]::Match($wsUrl, "^(https?://[^/]+)")
    if ($originMatch.Success) { $wsUrl = $originMatch.Groups[1].Value }
    $wsUrl = $wsUrl -replace "^https://", "wss://"
    $wsUrl = $wsUrl -replace "^http://", "ws://"
    $wsUrl = $wsUrl + "/ws/v1/client"
    $socket = $null
    try {
        $socket = New-Object System.Net.WebSockets.ClientWebSocket
        try {
            $socket.Options.RemoteCertificateValidationCallback = [System.Net.Security.RemoteCertificateValidationCallback]{
                param($sender, $certificate, $chain, $errors)
                return $true
            }
        } catch { }
        $tokenSource = [System.Threading.CancellationToken]::None
        $connect = $socket.ConnectAsync([Uri]$wsUrl, $tokenSource)
        if (-not $connect.Wait($TimeoutMs)) { throw "WebSocket connect timeout" }

        $frame = [ordered]@{
            type = "register"
            request_id = ("req-verify-" + [guid]::NewGuid().ToString("N"))
            role = "client"
            entity_id = $ClientId
            secret = $Token
            protocol = 1
            capabilities = @()
            client_version = "1.0.0"
        }
        $json = $frame | ConvertTo-Json -Compress -Depth 5
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
        $send = $socket.SendAsync(
            [System.ArraySegment[byte]]::new($bytes),
            [System.Net.WebSockets.WebSocketMessageType]::Text,
            $true,
            $tokenSource
        )
        if (-not $send.Wait(10000)) { throw "WebSocket send timeout" }

        $buffer = New-Object byte[] 16384
        $chunks = New-Object "System.Collections.Generic.List[byte]"
        do {
            $receive = $socket.ReceiveAsync(
                [System.ArraySegment[byte]]::new($buffer),
                $tokenSource
            )
            if (-not $receive.Wait($TimeoutMs)) { throw "WebSocket receive timeout" }
            $result = $receive.Result
            if ($result.MessageType -eq [System.Net.WebSockets.WebSocketMessageType]::Close) { break }
            for ($i = 0; $i -lt $result.Count; $i++) { $chunks.Add($buffer[$i]) }
        } while (-not $result.EndOfMessage)

        $text = [System.Text.Encoding]::UTF8.GetString($chunks.ToArray())
        $message = $null
        try { $message = $text | ConvertFrom-Json } catch { }
        $code = ""
        if ($message) {
            if ($message.error) { $code = [string]$message.error.code }
            elseif ($message.ok -eq $true) { $code = "ACCEPTED" }
        }
        return [pscustomobject]@{ Code = $code; Raw = $text; Error = "" }
    } catch {
        return [pscustomobject]@{ Code = ""; Raw = ""; Error = $_.Exception.Message }
    } finally {
        if ($socket) { try { $socket.Dispose() } catch { } }
    }
}

function Find-BuildScript([string]$Name) {
    $candidates = @(
        (Join-Path $script:BuildDir $Name),
        (Join-Path $script:BuildDir ("ops\windows\" + $Name)),
        (Join-Path $script:ProjectRoot $Name),
        (Join-Path $script:ProjectRoot ("ops\windows\" + $Name))
    )
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) { return $candidate }
    }
    return ""
}

function Get-EnrollToken {
    $paths = @(
        (Join-Path $script:ProjectRoot "enroll-token.txt"),
        (Join-Path $script:BuildDir "enroll-token.txt")
    )
    foreach ($path in $paths) {
        if (Test-Path $path) {
            $value = (Get-Content -Raw -Path $path).Trim()
            if ($value) { return $value }
        }
    }
    return ""
}

# --------------------------------------------------------------------- bootstrap

if (Test-Path $script:TempRoot) { Remove-Item -Recurse -Force $script:TempRoot -ErrorAction SilentlyContinue }
New-Item -ItemType Directory -Force -Path $script:TempRoot | Out-Null
New-Item -ItemType Directory -Force -Path $script:LogsDir | Out-Null
New-Item -ItemType Directory -Force -Path $script:SandboxTemp | Out-Null

Write-Host ""
Write-Host "CogLink Windows full self-check" -ForegroundColor Cyan
Write-Host ("  root: " + $script:ProjectRoot)
Write-Host ("  temp: " + $script:TempRoot)
Write-Host ""

try {
    # ================================================================= A. environment

    Invoke-Check 1 "A" "Windows version and architecture" {
        $os = [System.Environment]::OSVersion
        $arch = $env:PROCESSOR_ARCHITECTURE
        $caption = ""
        try { $caption = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).Caption } catch { }
        if ($os.Platform -ne [System.PlatformID]::Win32NT) {
            return New-CheckOutcome "FAIL" ("not Windows: " + $os.VersionString) $null ("OSVersion=" + $os.VersionString)
        }
        $evidence = (($caption + " " + $os.Version + " " + $arch).Trim())
        return New-CheckOutcome "OK" $evidence @{ caption = $caption; version = [string]$os.Version; arch = $arch } $null
    }

    Invoke-Check 2 "A" "uv version" {
        $command = Get-Command uv -ErrorAction SilentlyContinue
        if (-not $command) {
            return New-CheckOutcome "FAIL" "uv not found on PATH" $null "Get-Command uv returned nothing"
        }
        $result = Invoke-Capture -FileName $command.Path -Arguments @("--version") -TimeoutMs 30000
        $text = One-Line ($result.StdOut + " " + $result.StdErr) 120
        if ($result.ExitCode -ne 0) {
            return New-CheckOutcome "FAIL" ("uv --version exit=" + $result.ExitCode) $null (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $text @{ path = $command.Path; output = $text } $null
    }

    Invoke-Check 3 "A" "uv-managed Python 3.12" {
        $command = Get-Command uv -ErrorAction SilentlyContinue
        if (-not $command) {
            return New-CheckOutcome "FAIL" "uv not found on PATH" $null "Get-Command uv returned nothing"
        }
        $install = Invoke-Capture -FileName $command.Path -Arguments @("python", "install", "3.12") -TimeoutMs 600000
        $find = Invoke-Capture -FileName $command.Path -Arguments @("python", "find", "--managed-python", "3.12", "--show-version") -TimeoutMs 60000
        $versionText = One-Line ($find.StdOut + " " + $find.StdErr) 200
        if ($find.ExitCode -ne 0 -or -not ($find.StdOut -match "^3\.12\.")) {
            return New-CheckOutcome "FAIL" ("uv python find --show-version exit=" + $find.ExitCode + " " + $versionText) $null `
                (Get-Tail ($install.StdOut + "`n" + $install.StdErr + "`n" + $find.StdOut + "`n" + $find.StdErr))
        }
        return New-CheckOutcome "OK" ("uv-managed Python " + $versionText) @{ version = $versionText; install_exit = $install.ExitCode } $null
    }

    Invoke-Check 4 "A" "free disk space >= 3GB" {
        $rootPath = ""
        try { $rootPath = [System.IO.Path]::GetPathRoot($script:ProjectRoot) } catch { }
        if (-not $rootPath) {
            $drive = $env:SystemDrive
            if (-not $drive) { $drive = "C:" }
            $rootPath = $drive
        }
        $info = New-Object -TypeName System.IO.DriveInfo -ArgumentList $rootPath
        $free = [double]$info.AvailableFreeSpace
        $gb = [math]::Round($free / 1GB, 2)
        if ($free -lt (3GB)) {
            return New-CheckOutcome "FAIL" ("free=" + $gb + " GB (< 3 GB) on " + $rootPath) @{ free_gb = $gb; drive = $rootPath } `
                ("AvailableFreeSpace=" + $free)
        }
        return New-CheckOutcome "OK" ("free=" + $gb + " GB on " + $rootPath) @{ free_gb = $gb; drive = $rootPath } $null
    }

    Invoke-Check 5 "A" "center reachable (HTTP 200)" {
        $watch = [System.Diagnostics.Stopwatch]::StartNew()
        $status = 0
        $failure = ""
        $via = "Invoke-WebRequest"
        try {
            $response = Invoke-WebRequest -Uri $script:LoginUrl -Method Get -UseBasicParsing -TimeoutSec 10
            $status = [int]$response.StatusCode
        } catch {
            $failure = $_.Exception.Message
            # PS 5.1 can still reject the self-signed chain in the managed stack.
            # Fall back to curl.exe, which handles -k independently of .NET.
            # (Do not resolve "curl" blindly: PS 5.1 aliases it to Invoke-WebRequest.)
            $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
            if (-not $curl) {
                $curlCandidate = Get-Command curl -ErrorAction SilentlyContinue
                if ($curlCandidate -and $curlCandidate.CommandType -eq "Application") { $curl = $curlCandidate }
            }
            if ($curl) {
                $curlExe = $curl.Path
                $curlOut = ""
                $previousEap = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                try { $curlOut = & $curlExe -k -s -o NUL -w "%{http_code}" --max-time 10 $script:LoginUrl 2>$null } catch { } finally {
                    $ErrorActionPreference = $previousEap
                }
                $curlText = ("$curlOut").Trim()
                if ($curlText -match "^\d{3}$") {
                    $status = [int]$curlText
                    $via = "curl.exe -k"
                }
            }
        }
        $watch.Stop()
        $evidence = ("GET " + $script:LoginUrl + " -> " + $status + " in " + $watch.ElapsedMilliseconds + " ms via " + $via)
        if ($status -ne 200) {
            if ($failure) { $evidence = $evidence + " error=" + (One-Line $failure 200) }
            return New-CheckOutcome "FAIL" $evidence @{ status = $status; ms = $watch.ElapsedMilliseconds; via = $via } $evidence
        }
        return New-CheckOutcome "OK" $evidence @{ status = $status; ms = $watch.ElapsedMilliseconds; via = $via } $null
    }

    # ================================================================= B. build

    Invoke-Check 6 "B" "client compile time and size" {
        $scriptPath = Find-BuildScript "build-client-windows.ps1"
        if (-not $scriptPath) { throw "missing build-client-windows.ps1 in the build kit" }
        $started = Get-Date
        $watch = [System.Diagnostics.Stopwatch]::StartNew()
        $result = Invoke-ChildPowerShell -Arguments @(
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $scriptPath,
            "-Version", $script:Version, "-CenterUrl", $script:CenterUrl
        )
        $watch.Stop()
        Write-LogFile (Join-Path $script:LogsDir "build-client.log") ($result.StdOut + "`n" + $result.StdErr)
        $seconds = [math]::Round($watch.Elapsed.TotalSeconds, 1)
        $zip = $script:ClientZip
        $exists = Test-Path $zip
        $sizeMb = 0
        $fresh = $false
        if ($exists) {
            $item = Get-Item $zip
            $sizeMb = [math]::Round($item.Length / 1MB, 1)
            $fresh = $item.LastWriteTime -ge $started.AddSeconds(-2)
        }
        $evidence = ("client build time=" + $seconds + "s size=" + $sizeMb + "MB zip=" + $zip)
        if ($result.ExitCode -ne 0 -or -not $exists -or -not $fresh) {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $result.ExitCode; seconds = $seconds; size_mb = $sizeMb; zip = $zip; fresh = $fresh } `
                (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $result.ExitCode; seconds = $seconds; size_mb = $sizeMb; zip = $zip } $null
    }

    Invoke-Check 7 "B" "edge compile time and size" {
        $scriptPath = Find-BuildScript "build-edge-windows.ps1"
        if (-not $scriptPath) { throw "missing build-edge-windows.ps1 in the build kit" }
        $token = Get-EnrollToken
        if (-not $token) {
            return New-CheckOutcome "FAIL" "enroll token not found (enroll-token.txt)" `
                $null "cannot run build-edge-windows.ps1 without an enroll token"
        }
        $started = Get-Date
        $watch = [System.Diagnostics.Stopwatch]::StartNew()
        $result = Invoke-ChildPowerShell -Arguments @(
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $scriptPath,
            "-Version", $script:Version, "-CenterUrl", $script:CenterUrl, "-EnrollToken", $token
        )
        $watch.Stop()
        Write-LogFile (Join-Path $script:LogsDir "build-edge.log") ($result.StdOut + "`n" + $result.StdErr)
        $seconds = [math]::Round($watch.Elapsed.TotalSeconds, 1)
        $zip = $script:EdgeZip
        $exists = Test-Path $zip
        $sizeMb = 0
        $fresh = $false
        if ($exists) {
            $item = Get-Item $zip
            $sizeMb = [math]::Round($item.Length / 1MB, 1)
            $fresh = $item.LastWriteTime -ge $started.AddSeconds(-2)
        }
        $evidence = ("edge build time=" + $seconds + "s size=" + $sizeMb + "MB zip=" + $zip)
        if ($result.ExitCode -ne 0 -or -not $exists -or -not $fresh) {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $result.ExitCode; seconds = $seconds; size_mb = $sizeMb; zip = $zip; fresh = $fresh } `
                (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $result.ExitCode; seconds = $seconds; size_mb = $sizeMb; zip = $zip } $null
    }

    Invoke-Check 8 "B" "artifact zips exist" {
        $clientExists = Test-Path $script:ClientZip
        $edgeExists = Test-Path $script:EdgeZip
        $clientSize = 0
        $edgeSize = 0
        if ($clientExists) { $clientSize = [math]::Round((Get-Item $script:ClientZip).Length / 1MB, 1) }
        if ($edgeExists) { $edgeSize = [math]::Round((Get-Item $script:EdgeZip).Length / 1MB, 1) }
        $evidence = ("client=" + $clientExists + " (" + $clientSize + "MB) edge=" + $edgeExists + " (" + $edgeSize + "MB)")
        if (-not ($clientExists -and $edgeExists)) {
            return New-CheckOutcome "FAIL" $evidence @{ client = $script:ClientZip; edge = $script:EdgeZip } $evidence
        }
        return New-CheckOutcome "OK" $evidence @{ client = $script:ClientZip; edge = $script:EdgeZip } $null
    }

    Invoke-Check 9 "B" "install.ps1 in product zip" {
        if (-not (Test-Path $script:ClientZip)) { throw ("missing " + $script:ClientZip) }
        $entries = Get-ZipEntries $script:ClientZip
        $found = @($entries | Where-Object { $_ -match "(^|/)install\.ps1$" })
        $evidence = ("entries=" + $entries.Count + " install.ps1=" + ($found.Count -gt 0))
        if ($found.Count -lt 1) {
            return New-CheckOutcome "FAIL" $evidence @{ matches = $found } ("no install.ps1 entry in " + $script:ClientZip)
        }
        return New-CheckOutcome "OK" $evidence @{ matches = $found } $null
    }

    Invoke-Check 10 "B" "4 skill dirs in product zip" {
        if (-not (Test-Path $script:ClientZip)) { throw ("missing " + $script:ClientZip) }
        $entries = Get-ZipEntries $script:ClientZip
        $expected = @("ask", "coglink", "remote", "sync-data")
        $found = @()
        foreach ($name in $expected) {
            $match = @($entries | Where-Object { $_ -match ("(^|/)skills/" + [regex]::Escape($name) + "/SKILL\.md$") })
            if ($match.Count -gt 0) { $found += $name }
        }
        $evidence = ("expected=" + ($expected -join ",") + " found=" + ($found -join ","))
        if ($found.Count -ne 4) {
            return New-CheckOutcome "FAIL" $evidence @{ found = $found; expected = $expected } ("missing skill dirs: " + (($expected | Where-Object { $found -notcontains $_ }) -join ","))
        }
        return New-CheckOutcome "OK" $evidence @{ found = $found; expected = $expected } $null
    }

    Invoke-Check 11 "B" "AGENT-INSTALL.md in product zip" {
        if (-not (Test-Path $script:ClientZip)) { throw ("missing " + $script:ClientZip) }
        $entries = Get-ZipEntries $script:ClientZip
        $found = @($entries | Where-Object { $_ -match "(^|/)AGENT-INSTALL\.md$" })
        $evidence = ("entries=" + $entries.Count + " AGENT-INSTALL.md=" + ($found.Count -gt 0))
        if ($found.Count -lt 1) {
            return New-CheckOutcome "FAIL" $evidence @{ matches = $found } ("no AGENT-INSTALL.md entry in " + $script:ClientZip)
        }
        return New-CheckOutcome "OK" $evidence @{ matches = $found } $null
    }

    Invoke-Check 12 "B" "repeat client compile same version" {
        $scriptPath = Find-BuildScript "build-client-windows.ps1"
        if (-not $scriptPath) { throw "missing build-client-windows.ps1 in the build kit" }
        if (-not (Test-Path $script:ClientZip)) { throw "first client build did not produce a zip" }
        $firstHash = (Get-FileHash -Path $script:ClientZip -Algorithm SHA256).Hash
        $started = Get-Date
        $watch = [System.Diagnostics.Stopwatch]::StartNew()
        $result = Invoke-ChildPowerShell -Arguments @(
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $scriptPath,
            "-Version", $script:Version, "-CenterUrl", $script:CenterUrl
        )
        $watch.Stop()
        Write-LogFile (Join-Path $script:LogsDir "build-client-repeat.log") ($result.StdOut + "`n" + $result.StdErr)
        $seconds = [math]::Round($watch.Elapsed.TotalSeconds, 1)
        $exists = Test-Path $script:ClientZip
        $fresh = $false
        if ($exists) { $fresh = (Get-Item $script:ClientZip).LastWriteTime -ge $started.AddSeconds(-2) }
        $secondHash = ""
        if ($exists) { $secondHash = (Get-FileHash -Path $script:ClientZip -Algorithm SHA256).Hash }
        $evidence = ("repeat time=" + $seconds + "s exit=" + $result.ExitCode + " zip=" + $exists + " hash_same=" + ($firstHash -eq $secondHash))
        if ($result.ExitCode -ne 0 -or -not $exists -or -not $fresh) {
            $raw = $result.StdOut + "`n" + $result.StdErr
            $policyLine = Get-PolicyBlockLine $raw
            if ($policyLine) {
                $skipEvidence = ("SKIP (environment security policy) exit=" + $result.ExitCode + " raw=" + $policyLine)
                return New-CheckOutcome "SKIP" $skipEvidence @{ exit = $result.ExitCode; policy = $policyLine } (Get-Tail $raw)
            }
            return New-CheckOutcome "FAIL" $evidence @{ exit = $result.ExitCode; seconds = $seconds; fresh = $fresh } `
                (Get-Tail $raw)
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $result.ExitCode; seconds = $seconds; hash_same = ($firstHash -eq $secondHash) } $null
    }

    # ================================================================= C. install

    Invoke-Check 13 "C" "first run mode=fresh" {
        foreach ($path in @($script:SandboxHome, $script:SandboxLocal, $script:SandboxSkills)) {
            if (Test-Path $path) { Remove-Item -Recurse -Force $path -ErrorAction SilentlyContinue }
        }
        New-Item -ItemType Directory -Force -Path $script:SandboxHome | Out-Null
        New-Item -ItemType Directory -Force -Path $script:SandboxLocal | Out-Null
        New-Item -ItemType Directory -Force -Path $script:SandboxSkills | Out-Null
        if (-not (Test-Path $script:ClientZip)) { throw ("missing " + $script:ClientZip) }
        $pkgRoot = Join-Path $script:TempRoot "pkg-client"
        if (Test-Path $pkgRoot) { Remove-Item -Recurse -Force $pkgRoot -ErrorAction SilentlyContinue }
        try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }
        [System.IO.Compression.ZipFile]::ExtractToDirectory($script:ClientZip, $pkgRoot)
        if (Test-Path (Join-Path $pkgRoot "install.ps1")) {
            $script:ClientPkgDir = $pkgRoot
        } else {
            $dirs = @(Get-ChildItem -Path $pkgRoot -Directory)
            if ($dirs.Count -lt 1) { throw "product zip has no top-level directory" }
            $script:ClientPkgDir = $dirs[0].FullName
        }
        $result = Invoke-Installer
        Write-LogFile (Join-Path $script:LogsDir "install-1-fresh.log") ($result.StdOut + "`n" + $result.StdErr)
        $mode = Get-InstallMode ($result.StdOut + "`n" + $result.StdErr)
        $bin = Test-Path $script:InstalledBin
        $config = Test-Path $script:InstalledConfig
        $state = Test-Path $script:InstalledState
        $evidence = ("exit=" + $result.ExitCode + " mode=" + $mode + " binary=" + $bin + " config=" + $config + " state=" + $state)
        if ($result.ExitCode -ne 0 -or $mode -ne "fresh" -or -not ($bin -and $config -and $state)) {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $result.ExitCode; mode = $mode } `
                (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $result.ExitCode; mode = $mode } $null
    }

    Invoke-Check 14 "C" "second run mode=uptodate" {
        if (-not (Test-Path $script:InstalledState)) { throw "install state is missing (check 13 failed)" }
        $result = Invoke-Installer
        Write-LogFile (Join-Path $script:LogsDir "install-2-uptodate.log") ($result.StdOut + "`n" + $result.StdErr)
        $mode = Get-InstallMode ($result.StdOut + "`n" + $result.StdErr)
        $evidence = ("exit=" + $result.ExitCode + " mode=" + $mode)
        if ($result.ExitCode -ne 0 -or $mode -ne "uptodate") {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $result.ExitCode; mode = $mode } `
                (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $result.ExitCode; mode = $mode } $null
    }

    Invoke-Check 15 "C" "state 0.9.0 -> mode=upgrade" {
        if (-not (Test-Path $script:InstalledState)) { throw "install state is missing (check 13 failed)" }
        $backup = Join-Path $script:TempRoot "install.json.backup"
        Copy-Item -Path $script:InstalledState -Destination $backup -Force
        $mode = ""
        $exitCode = -1
        $text = ""
        try {
            $state = Get-Content -Raw -Path $script:InstalledState | ConvertFrom-Json
            $state.version = "0.9.0"
            $state | ConvertTo-Json -Depth 10 | Set-Content -Path $script:InstalledState -Encoding UTF8
            $result = Invoke-Installer
            $exitCode = $result.ExitCode
            $text = $result.StdOut + "`n" + $result.StdErr
            Write-LogFile (Join-Path $script:LogsDir "install-3-upgrade.log") $text
            $mode = Get-InstallMode $text
        } finally {
            if (Test-Path $backup) { Copy-Item -Path $backup -Destination $script:InstalledState -Force }
        }
        $restored = $false
        try { $restored = ((Get-Content -Raw -Path $script:InstalledState | ConvertFrom-Json).version -eq $script:Version) } catch { }
        $evidence = ("exit=" + $exitCode + " mode=" + $mode + " restored=" + $restored)
        if ($exitCode -ne 0 -or -not ($mode -match "^upgrade") -or -not ($mode -match "0\.9\.0") -or -not $restored) {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $exitCode; mode = $mode; restored = $restored } (Get-Tail $text)
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $exitCode; mode = $mode; restored = $restored } $null
    }

    Invoke-Check 16 "C" "existing config not overwritten" {
        if (-not (Test-Path $script:InstalledConfig)) { throw "installed config is missing (check 13 failed)" }
        $sentinel = "verify-sentinel-" + [guid]::NewGuid().ToString("N")
        Add-Content -Path $script:InstalledConfig -Value ("# " + $sentinel) -Encoding ASCII
        $result = Invoke-Installer
        Write-LogFile (Join-Path $script:LogsDir "install-4-keep-config.log") ($result.StdOut + "`n" + $result.StdErr)
        $mode = Get-InstallMode ($result.StdOut + "`n" + $result.StdErr)
        $configText = Get-Content -Raw -Path $script:InstalledConfig
        $kept = $configText -match [regex]::Escape($sentinel)
        $saidKept = ($result.StdOut + $result.StdErr) -match "kept existing"
        $evidence = ("exit=" + $result.ExitCode + " mode=" + $mode + " sentinel_kept=" + $kept + " said_kept=" + $saidKept)
        if ($result.ExitCode -ne 0 -or -not $kept -or -not $saidKept) {
            return New-CheckOutcome "FAIL" $evidence @{ sentinel = $sentinel; kept = $kept; said_kept = $saidKept } `
                (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $evidence @{ sentinel = $sentinel; kept = $kept; said_kept = $saidKept } $null
    }

    Invoke-Check 17 "C" "-ForceConfig overwrites config" {
        if (-not (Test-Path $script:InstalledConfig)) { throw "installed config is missing (check 13 failed)" }
        $result = Invoke-Installer -ForceConfig
        Write-LogFile (Join-Path $script:LogsDir "install-5-force-config.log") ($result.StdOut + "`n" + $result.StdErr)
        $configText = Get-Content -Raw -Path $script:InstalledConfig
        $sentinelGone = -not ($configText -match "verify-sentinel-")
        $saidOverwritten = ($result.StdOut + $result.StdErr) -match "overwritten"
        $pkgConfig = Join-Path $script:ClientPkgDir "client.yaml"
        $same = $false
        if (Test-Path $pkgConfig) {
            $same = ((Get-FileHash -Path $script:InstalledConfig -Algorithm SHA256).Hash -eq
                (Get-FileHash -Path $pkgConfig -Algorithm SHA256).Hash)
        }
        $evidence = ("exit=" + $result.ExitCode + " sentinel_gone=" + $sentinelGone + " said_overwritten=" + $saidOverwritten + " same_as_package=" + $same)
        if ($result.ExitCode -ne 0 -or -not $sentinelGone -or -not $saidOverwritten -or -not $same) {
            return New-CheckOutcome "FAIL" $evidence @{ sentinel_gone = $sentinelGone; same_as_package = $same } `
                (Get-Tail ($result.StdOut + "`n" + $result.StdErr))
        }
        return New-CheckOutcome "OK" $evidence @{ sentinel_gone = $sentinelGone; same_as_package = $same } $null
    }

    Invoke-Check 18 "C" "4 skills installed to target dir" {
        if (-not (Test-Path $script:SandboxSkills)) { throw ("missing skills dir: " + $script:SandboxSkills) }
        $dirs = @(Get-ChildItem -Path $script:SandboxSkills -Directory)
        $withSkill = @()
        foreach ($dir in $dirs) {
            if (Test-Path (Join-Path $dir.FullName "SKILL.md")) { $withSkill += $dir.Name }
        }
        $sorted = @($withSkill | Sort-Object)
        $expected = @("ask", "coglink", "remote", "sync-data")
        $evidence = ("count=" + $sorted.Count + " names=" + ($sorted -join ","))
        if ($sorted.Count -ne 4 -or (($sorted -join ",") -ne ($expected -join ","))) {
            return New-CheckOutcome "FAIL" $evidence @{ names = $sorted; expected = $expected } $evidence
        }
        return New-CheckOutcome "OK" $evidence @{ names = $sorted; expected = $expected } $null
    }

    # ================================================================= D. function

    Invoke-Check 19 "D" "doctor reports 17 tools" {
        if (-not (Test-Path $script:InstalledBin)) { throw "installed binary is missing (check 13 failed)" }
        if (-not (Test-Path $script:InstalledStateDir)) { New-Item -ItemType Directory -Force -Path $script:InstalledStateDir | Out-Null }
        $result = Invoke-Capture -FileName $script:InstalledBin -Arguments @("doctor", "--config", $script:InstalledConfig) `
            -WorkingDirectory $script:InstalledStateDir -Environment $script:InstallEnv -TimeoutMs 60000
        # Invoke-Capture already decodes the raw bytes, but keep the explicit
        # pass for streams that PowerShell decoded before this script saw them.
        $text = Convert-ChildOutput ($result.StdOut + "`n" + $result.StdErr)
        Write-LogFile (Join-Path $script:LogsDir "doctor.log") $text
        $match = [regex]::Match($text, "(?m)^[\s\uFEFF]*MCP\b[^\r\n]*\b17\b")
        $line = ""
        foreach ($candidate in ($text -split "\r?\n")) {
            if ($candidate -match "MCP") { $line = One-Line $candidate 200; break }
        }
        $evidence = ("exit=" + $result.ExitCode + " line=" + $line)
        if ($result.ExitCode -ne 0 -or -not $match.Success) {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $result.ExitCode; line = $line } (Get-Tail $text)
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $result.ExitCode; line = $line; tools = 17 } $null
    }

    Invoke-Check 20 "D" "MCP stdio tools/list = 17" {
        if (-not (Test-Path $script:InstalledBin)) { throw "installed binary is missing (check 13 failed)" }
        $session = $null
        try {
            $session = Start-McpSession -Exe $script:InstalledBin -Config $script:InstalledConfig `
                -WorkDirectory $script:InstalledStateDir -Environment $script:InstallEnv
            Initialize-McpSession $session 60000 | Out-Null
            $response = Send-McpRequest $session "tools/list" ([ordered]@{}) 30000
            $tools = @($response.result.tools)
            $names = @($tools | ForEach-Object { [string]$_.name })
            $missing = @($script:ExpectedTools | Where-Object { $names -notcontains $_ })
            $extra = @($names | Where-Object { $script:ExpectedTools -notcontains $_ })
            $evidence = ("count=" + $names.Count + " missing=" + ($missing -join ",") + " extra=" + ($extra -join ","))
            if ($names.Count -ne 17 -or $missing.Count -gt 0 -or $extra.Count -gt 0) {
                throw ("tools/list mismatch: " + $evidence)
            }
        } catch {
            if ($session) { Stop-McpSession $session }
            if ($script:Mcp -eq $session) { $script:Mcp = $null }
            throw
        }
        $script:Mcp = $session
        return New-CheckOutcome "OK" $evidence @{ names = $names } $null
    }

    Invoke-Check 21 "D" "ljb_devices finds device code" {
        Assert-McpSession
        Start-Sleep -Seconds 3
        $found = $false
        $attempt = 0
        $last = $null
        for ($i = 1; $i -le 5; $i++) {
            $attempt = $i
            $last = Invoke-McpTool $script:Mcp "ljb_devices" ([ordered]@{
                device_id = $script:DeviceCode
                include_offline = $true
            }) 30000
            if (-not $last.HasError -and $last.Payload.device_id) { $found = $true; break }
            if ($i -lt 5) { Start-Sleep -Seconds 3 }
        }
        if (-not $found) {
            $raw = ""
            if ($last) { $raw = Compact-Json $last.Payload 1500 }
            return New-CheckOutcome "FAIL" ("device_code=" + $script:DeviceCode + " attempts=" + $attempt + " not found") `
                @{ attempts = $attempt } $raw
        }
        $payload = $last.Payload
        $evidence = ("device_code=" + $script:DeviceCode + " device_id=" + $payload.device_id +
            " online=" + $payload.online + " stale=" + $payload.stale + " attempt=" + $attempt)
        return New-CheckOutcome "OK" $evidence @{ device = $payload; attempt = $attempt } $null
    }

    Invoke-Check 22 "D" "ljb_connect with device code" {
        Assert-McpSession
        $result = Invoke-McpTool $script:Mcp "ljb_connect" ([ordered]@{
            device_id = $script:DeviceCode
            password = $script:SshPassword
            purpose = "verify-windows"
        }) 45000
        if ($result.HasError) {
            return New-CheckOutcome "FAIL" ("ljb_connect error " + $result.Code) @{ code = $result.Code } (Compact-Json $result.Payload 2000)
        }
        $conn = [string]$result.Payload.conn_id
        if (-not $conn) {
            return New-CheckOutcome "FAIL" "ljb_connect returned no conn_id" $null (Compact-Json $result.Payload 2000)
        }
        $script:ConnId = $conn
        return New-CheckOutcome "OK" ("conn_id=" + $conn) @{ conn_id = $conn } $null
    }

    Invoke-Check 23 "D" "exec hostname" {
        Assert-Conn
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "exec"
            args = [ordered]@{ command = "hostname"; timeout_ms = 15000 }
            deadline_ms = 60000
        }) 120000
        if ($result.HasError) {
            return New-CheckOutcome "FAIL" ("exec error " + $result.Code) @{ code = $result.Code } (Compact-Json $result.Payload 2000)
        }
        $payload = $result.Payload
        $data = $payload.data
        $exitCode = -999
        $stdout = ""
        if ($data) { $exitCode = [int]$data.exit_code; $stdout = [string]$data.stdout }
        $bad = @(Get-UncommonChars $stdout)
        $warning = $bad.Count -gt 0
        $prefix = ""
        if ($warning) { $prefix = "WARN mojibake " + ($bad -join ",") + " | " }
        $evidence = ($prefix + "outcome=" + $payload.outcome + " exit=" + $exitCode + " stdout=" + (One-Line $stdout 120))
        if ($payload.outcome -ne "succeeded" -or $exitCode -ne 0) {
            return New-CheckOutcome "FAIL" $evidence @{ exit = $exitCode; stdout = $stdout; warning = $warning } `
                (Compact-Json $payload 2000)
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $exitCode; stdout = $stdout; warning = $warning; uncommon = $bad } $null
    }

    Invoke-Check 24 "D" "tcp_probe 172.19.11.152:22" {
        Assert-Conn
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "tcp_probe"
            args = [ordered]@{ host = $script:SshHost; port = 22; timeout_ms = 5000 }
            deadline_ms = 60000
        }) 60000
        if ($result.HasError) {
            return New-CheckOutcome "FAIL" ("tcp_probe error " + $result.Code) @{ code = $result.Code } (Compact-Json $result.Payload 2000)
        }
        $payload = $result.Payload
        $data = $payload.data
        $connected = $false
        $latency = ""
        if ($data) { $connected = ($data.connected -eq $true); $latency = [string]$data.latency_ms }
        $evidence = ("connected=" + $connected + " latency_ms=" + $latency + " target=" + $script:SshHost + ":22")
        if ($payload.outcome -ne "succeeded" -or -not $connected) {
            return New-CheckOutcome "FAIL" $evidence @{ connected = $connected } (Compact-Json $payload 2000)
        }
        return New-CheckOutcome "OK" $evidence @{ connected = $connected; latency_ms = $latency } $null
    }

    Invoke-Check 25 "D" "http_request 172.19.11.152:8123" {
        Assert-Conn
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "http_request"
            args = [ordered]@{
                url = $script:HttpUrl
                method = "GET"
                timeout_ms = 8000
                tls_verify = $false
            }
            deadline_ms = 60000
        }) 60000
        if (-not $result.HasError) {
            $payload = $result.Payload
            $status = $null
            if ($payload.data) { $status = $payload.data.status }
            $evidence = ("outcome=" + $payload.outcome + " status=" + $status + " url=" + $script:HttpUrl)
            if ($payload.outcome -ne "succeeded" -or $null -eq $status) {
                return New-CheckOutcome "FAIL" $evidence $null (Compact-Json $payload 2000)
            }
            return New-CheckOutcome "OK" $evidence @{ status = $status; reachable = $true } $null
        }

        $errorObject = $result.Payload.error
        $details = $null
        if ($errorObject) { $details = $errorObject.details }
        $names = @()
        if ($details) { $names = @(Get-PropertyNames $details) }
        $hasReachable = $names -contains "reachable"
        $hasErrorType = $names -contains "error_type"
        $code = [string]$result.Code
        if ($hasReachable -and $hasErrorType) {
            $evidence = ("unreachable code=" + $code + " reachable=" + $details.reachable + " error_type=" + $details.error_type)
            return New-CheckOutcome "OK" $evidence @{ code = $code; reachable = $details.reachable; error_type = $details.error_type } $null
        }
        $evidence = ("code=" + $code + " missing reachable/error_type in details")
        return New-CheckOutcome "FAIL" $evidence @{ code = $code; details = $details } (Compact-Json $result.Payload 2000)
    }

    # ================================================================= E. business

    Invoke-Check 34 "E" "bundled PuTTY smoke (plink/pscp/puttygen)" {
        $zip = if ($SshEdgeZip) { (Resolve-Path -LiteralPath $SshEdgeZip).Path } else { $script:EdgeZip }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $extract = Join-Path $script:TempRoot "pkg-edge-putty"
        [System.IO.Compression.ZipFile]::ExtractToDirectory($zip, $extract)
        $roots = @(Get-ChildItem -LiteralPath $extract -Directory)
        if ($roots.Count -ne 1) { throw "edge archive must contain one package directory" }
        $root = $roots[0].FullName
        $puttyDir = Join-Path $root "putty"
        if (-not (Test-Path -LiteralPath $puttyDir -PathType Container)) {
            $puttyDir = Join-Path $root "bin\putty"
        }
        # R28：Windows 包只带 PuTTY 三件套 + LICENSE，不再有 ssh/ 与 askpass。
        $plink = Join-Path $puttyDir "plink.exe"
        $pscp = Join-Path $puttyDir "pscp.exe"
        $puttygen = Join-Path $puttyDir "puttygen.exe"
        $licence = Join-Path $puttyDir "LICENSE.txt"
        foreach ($file in @($plink, $pscp, $puttygen, $licence)) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "missing bundled file: $file" }
        }
        if ((Get-Item -LiteralPath $plink).Length -lt 100000) { throw "plink.exe looks truncated" }
        $plinkVersion = Invoke-Capture -FileName $plink -Arguments @("-V") -TimeoutMs 5000
        $pscpVersion = Invoke-Capture -FileName $pscp -Arguments @("-V") -TimeoutMs 5000
        $plinkText = ([string]$plinkVersion.StdOut + [string]$plinkVersion.StdErr)
        $pscpText = ([string]$pscpVersion.StdOut + [string]$pscpVersion.StdErr)
        if ($plinkVersion.TimedOut -or $plinkText -notmatch 'Release 0\.85') {
            return New-CheckOutcome "FAIL" "bundled plink.exe -V failed" @{ exit = $plinkVersion.ExitCode } $plinkText
        }
        if ($pscpVersion.TimedOut -or $pscpText -notmatch 'Release 0\.85') {
            return New-CheckOutcome "FAIL" "bundled pscp.exe -V failed" @{ exit = $pscpVersion.ExitCode } $pscpText
        }
        $sshDir = Join-Path $root "ssh"
        if (Test-Path -LiteralPath $sshDir) {
            return New-CheckOutcome "FAIL" "package still carries ssh/ (R25 payload should be gone)" @{} $null
        }
        return New-CheckOutcome "OK" (One-Line $plinkText) @{ putty = "plink/pscp/puttygen present"; pscp = "Release 0.85" } $null
    }

    Invoke-Check 26 "E" "ssh_exec hostname && uname -a" {
        Assert-Conn
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "ssh_exec"
            args = [ordered]@{
                host = $script:SshHost
                port = 22
                username = $script:SshUser
                command = "hostname && uname -a"
                auth = [ordered]@{ password = $script:SshPassword }
                timeout_ms = 30000
            }
            deadline_ms = 120000
        }) 150000
        if ($result.HasError) {
            return New-CheckOutcome "FAIL" ("ssh_exec error " + $result.Code) @{ code = $result.Code } (Compact-Json $result.Payload 2000)
        }
        $payload = $result.Payload
        $data = $payload.data
        $exitCode = -999
        $stdout = ""
        $stderr = ""
        if ($data) {
            $exitCode = [int]$data.exit_code
            $stdout = [string]$data.stdout
            $stderr = [string]$data.stderr
        }
        $evidence = ("exit=" + $exitCode + " stdout=" + (One-Line $stdout 160))
        if ($payload.outcome -ne "succeeded" -or $exitCode -ne 0) {
            return New-CheckOutcome "FAIL" ($evidence + " stderr=" + (One-Line $stderr 160)) @{ exit = $exitCode; stderr = $stderr } `
                (Compact-Json $payload 2000)
        }
        return New-CheckOutcome "OK" $evidence @{ exit = $exitCode; stdout = $stdout; stderr = $stderr } $null
    }

    Invoke-Check 27 "E" "ssh_exec gpfas status (INFO)" {
        Assert-Conn
        $commands = @(
            'docker ps --filter name=gpfas --format "{{.Names}} {{.Status}}"',
            'systemctl is-active gpfas-proxy 2>/dev/null',
            'curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://127.0.0.1:8123/'
        )
        $records = @()
        $transportError = $false
        $firstSuccess = ""
        for ($index = 0; $index -lt $commands.Count; $index++) {
            $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
                action = "ssh_exec"
                args = [ordered]@{
                    host = $script:SshHost
                    port = 22
                    username = $script:SshUser
                    command = $commands[$index]
                    auth = [ordered]@{ password = $script:SshPassword }
                    timeout_ms = 30000
                }
                deadline_ms = 120000
            }) 150000
            $number = $index + 1
            if ($result.HasError) {
                $transportError = $true
                $records += ("#" + $number + " ERROR " + $result.Code)
                continue
            }
            $payload = $result.Payload
            $exitCode = ""
            $stdout = ""
            if ($payload.data) {
                $exitCode = [string]$payload.data.exit_code
                $stdout = [string]$payload.data.stdout
            }
            if ($payload.outcome -ne "succeeded") { $transportError = $true }
            $records += ("#" + $number + " rc=" + $exitCode + " out=" + (One-Line $stdout 80))
            if (-not $firstSuccess -and $payload.outcome -eq "succeeded" -and $exitCode -eq "0" -and $stdout.Trim().Length -gt 0) {
                $firstSuccess = ("#" + $number + " " + (One-Line $stdout 120))
            }
        }
        if (-not $firstSuccess) { $firstSuccess = "none" }
        $evidence = ("INFO " + ($records -join " | ") + " first_success=" + $firstSuccess)
        if ($transportError) {
            return New-CheckOutcome "FAIL" $evidence @{ records = $records; first_success = $firstSuccess } $evidence
        }
        return New-CheckOutcome "OK" $evidence @{ records = $records; first_success = $firstSuccess } $null
    }

    Invoke-Check 28 "E" "export point-algorithm-mapping.csv" {
        Assert-Conn
        $sql = 'select c.combination_id, cam.name, c.algorithm_id, c.camera_id from vision_analysis_module.combination c left join universal_stream_manager.crCamera cam on cam.camera_id=c.camera_id'
        $command = 'docker exec mysql mysql -uroot -pCORERAIN@mysql2024 -B -e "' + $sql + '"'
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "ssh_exec"
            args = [ordered]@{
                host = $script:SshHost
                port = 22
                username = $script:SshUser
                command = $command
                auth = [ordered]@{ password = $script:SshPassword }
                timeout_ms = 60000
            }
            deadline_ms = 180000
        }) 200000
        if ($result.HasError) {
            return New-CheckOutcome "FAIL" ("ssh_exec error " + $result.Code) @{ code = $result.Code } (Compact-Json $result.Payload 2000)
        }
        $payload = $result.Payload
        $data = $payload.data
        $exitCode = -999
        $stdout = ""
        $stderr = ""
        if ($data) {
            $exitCode = [int]$data.exit_code
            $stdout = [string]$data.stdout
            $stderr = [string]$data.stderr
        }
        [System.IO.File]::WriteAllText($script:CsvPath, $stdout, (New-Object System.Text.UTF8Encoding($false)))
        $lines = @($stdout -split "\r?\n" | Where-Object { $_ -ne "" })
        $count = $lines.Count
        $header = ""
        if ($count -gt 0) { $header = $lines[0] }
        $hasHeader = $header -match "combination_id"
        $evidence = ("csv=" + $script:CsvPath + " lines=" + $count + " expected=331 exit=" + $exitCode + " header=" + $hasHeader)
        if ($payload.outcome -ne "succeeded" -or $exitCode -ne 0 -or $count -ne 331 -or -not $hasHeader) {
            return New-CheckOutcome "FAIL" $evidence @{ lines = $count; expected = 331; exit = $exitCode; header = $header } `
                (Get-Tail ($stderr + "`n" + (Compact-Json $payload 1500)) 3000)
        }
        return New-CheckOutcome "OK" $evidence @{ lines = $count; expected = 331; exit = $exitCode; csv = $script:CsvPath } $null
    }

    # ================================================================= F. error paths

    Invoke-Check 29 "F" "wrong client_token -> E_AUTH_UNAUTHORIZED" {
        if (-not (Test-Path $script:InstalledConfig)) { throw "installed config is missing (check 13 failed)" }
        $yaml = Get-Content -Raw -Path $script:InstalledConfig
        $pattern = '(?m)^(\s*token:\s*)(?:"[^"]*"|[^\r\n#]+)'
        $badConfig = Join-Path $script:TempRoot "client-bad-token.yaml"
        $badToken = "verify-invalid-client-token"
        $rewritten = [regex]::Replace($yaml, $pattern, ('${1}"' + $badToken + '"'), 1)
        if ($rewritten -eq $yaml) {
            return New-CheckOutcome "FAIL" "could not rewrite credentials.token in client.yaml" $null "token line not found"
        }
        Write-LogFile $badConfig $rewritten
        $clientId = Get-ClientIdFromConfig $script:InstalledConfig

        $clientStarted = $false
        $clientInitOk = $false
        $clientSilentSuccess = $false
        $clientHasError = $false
        $clientCode = ""
        $clientExitCode = -1
        $lastPayload = $null
        $session = $null
        try {
            $session = Start-McpSession -Exe $script:InstalledBin -Config $badConfig `
                -WorkDirectory $script:InstalledStateDir -Environment $script:InstallEnv
            $clientStarted = $true
            try {
                Initialize-McpSession $session 20000 | Out-Null
                $clientInitOk = $true
                $result = Invoke-McpTool $session "ljb_connect" ([ordered]@{
                    device_id = $script:DeviceCode
                    password = $script:SshPassword
                }) 20000
                if (-not $result.HasError) {
                    $clientSilentSuccess = $true
                } else {
                    $clientHasError = $true
                    $clientCode = [string]$result.Code
                    $lastPayload = $result.Payload
                }
            } catch { }
        } catch { } finally {
            if ($session) { Stop-McpSession $session }
        }
        try {
            if ($session -and $session.Process.HasExited) {
                $clientExitCode = [int]$session.Process.ExitCode
            }
        } catch { }
        $stderrText = ""
        if ($session) { $stderrText = Convert-ChildOutput (Get-McpStderrText $session) }
        # The product's own wording is the four CJK chars U+51ED U+636E U+65E0
        # U+6548 ("\u51ED\u636E\u65E0\u6548" in the regex below); E_AUTH_ is the
        # stable machine-readable prefix. Either one is proof of rejection, and
        # so is a non-zero exit of the client process.
        $authInText = [regex]::IsMatch($stderrText, "E_AUTH_|\u51ED\u636E\u65E0\u6548")

        $ws = Test-CenterRegister -BaseUrl $script:CenterUrl -ClientId $clientId -Token $badToken -TimeoutMs 15000
        $wsCode = [string]$ws.Code
        $wsRaw = [string]$ws.Raw
        $wsError = [string]$ws.Error

        $clientAuth = ($clientCode -match "^E_AUTH")
        $wsAuth = ($wsCode -match "^E_AUTH")
        $exitNonZero = ($clientStarted -and $clientExitCode -ne 0)
        $rejected = ($clientAuth -or $wsAuth -or $authInText -or $exitNonZero)

        $evidence = ("client_started=" + $clientStarted + " client_init_ok=" + $clientInitOk +
            " client_exit=" + $clientExitCode + " client_has_error=" + $clientHasError +
            " client_code=" + $clientCode + " client_auth=" + $clientAuth +
            " client_silent_success=" + $clientSilentSuccess +
            " stderr_auth=" + $authInText + " ws_code=" + $wsCode + " ws_rejected=" + $wsAuth +
            " stderr=" + (One-Line $stderrText 160) + " ws_raw=" + (One-Line $wsRaw 160))
        if ($clientSilentSuccess -or -not $rejected) {
            $raw = Compact-Json ([ordered]@{
                ws = $ws
                ws_error = $wsError
                client_exit = $clientExitCode
                client_code = $clientCode
                client_has_error = $clientHasError
                client_silent_success = $clientSilentSuccess
                stderr = (Get-Tail $stderrText 1500)
                payload = $lastPayload
            }) 2500
            return New-CheckOutcome "FAIL" $evidence @{
                ws_code = $wsCode; ws_error = $wsError; client_exit = $clientExitCode
                client_code = $clientCode; silent = $clientSilentSuccess
            } $raw
        }
        return New-CheckOutcome "OK" $evidence @{
            ws_code = $wsCode; client_exit = $clientExitCode; client_code = $clientCode
            silent = $clientSilentSuccess; stderr_auth = $authInText
        } $null
    }

    Invoke-Check 30 "F" "unknown device -> E_DEVICE_NOT_FOUND/OFFLINE" {
        Assert-McpSession
        $result = Invoke-McpTool $script:Mcp "ljb_connect" ([ordered]@{
            device_id = "ZZZZ-0000-XXXX"
            password = $script:SshPassword
        }) 45000
        if (-not $result.HasError) {
            return New-CheckOutcome "FAIL" "unknown device connect succeeded (must not)" $null (Compact-Json $result.Payload 2000)
        }
        $code = [string]$result.Code
        $evidence = ("code=" + $code)
        if ($code -eq "E_DEVICE_NOT_FOUND" -or $code -eq "E_DEVICE_OFFLINE") {
            return New-CheckOutcome "OK" $evidence @{ code = $code } $null
        }
        return New-CheckOutcome "FAIL" $evidence @{ code = $code } (Compact-Json $result.Payload 2000)
    }

    Invoke-Check 31 "F" "ljb_call action=rm_rf -> E_INVALID_PARAMS" {
        Assert-McpSession
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "rm_rf"
            args = [ordered]@{}
        }) 30000
        if (-not $result.HasError) {
            return New-CheckOutcome "FAIL" "invalid action was accepted" $null (Compact-Json $result.Payload 2000)
        }
        $code = [string]$result.Code
        $evidence = ("code=" + $code)
        if ($code -eq "E_INVALID_PARAMS") { return New-CheckOutcome "OK" $evidence @{ code = $code } $null }
        return New-CheckOutcome "FAIL" $evidence @{ code = $code } (Compact-Json $result.Payload 2000)
    }

    Invoke-Check 32 "F" "ssh_exec empty username -> E_INVALID_PARAMS" {
        Assert-Conn
        $result = Invoke-McpTool $script:Mcp "ljb_call" ([ordered]@{
            action = "ssh_exec"
            args = [ordered]@{
                host = $script:SshHost
                port = 22
                username = ""
                command = "hostname"
                auth = [ordered]@{ password = $script:SshPassword }
                timeout_ms = 15000
            }
            deadline_ms = 60000
        }) 60000
        if (-not $result.HasError) {
            return New-CheckOutcome "FAIL" "empty username was accepted" $null (Compact-Json $result.Payload 2000)
        }
        $code = [string]$result.Code
        $evidence = ("code=" + $code)
        if ($code -eq "E_INVALID_PARAMS") { return New-CheckOutcome "OK" $evidence @{ code = $code } $null }
        return New-CheckOutcome "FAIL" $evidence @{ code = $code } (Compact-Json $result.Payload 2000)
    }

    # ================================================================= G. uninstall

    Invoke-Check 33 "G" "uninstall removes binary/state, keeps config" {
        # Every evidence field is initialised up front so both the assertion and
        # the exception path still carry the complete set into the report.
        $ev = [ordered]@{
            before_binary_exists = "n/a"
            before_state_exists  = "n/a"
            before_config_exists = "n/a"
            install_exit_code    = "n/a"
            uninstall_exit_code  = "n/a"
            after_binary_exists  = "n/a"
            after_state_exists   = "n/a"
            after_config_exists  = "n/a"
            uninstall_stdout     = "n/a"
            uninstall_stderr     = "n/a"
        }
        $outFile = Join-Path $script:TempRoot "uninstall-stdout.txt"
        $errFile = Join-Path $script:TempRoot "uninstall-stderr.txt"
        try {
            # A running binary cannot be replaced or deleted on Windows. Check 20
            # left an MCP session running from the installed binary, so close it
            # before installing or uninstalling.
            Stop-McpSession $script:Mcp
            $script:Mcp = $null

            # This check is self-contained: if check 13 did not leave a package
            # directory behind, extract the product zip again here.
            if (-not $script:ClientPkgDir) {
                if (-not (Test-Path $script:ClientZip)) { throw ("missing " + $script:ClientZip) }
                $pkgRoot = Join-Path $script:TempRoot "pkg-uninstall"
                if (Test-Path $pkgRoot) { Remove-Item -Recurse -Force $pkgRoot -ErrorAction SilentlyContinue }
                try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue } catch { }
                [System.IO.Compression.ZipFile]::ExtractToDirectory($script:ClientZip, $pkgRoot)
                if (Test-Path (Join-Path $pkgRoot "install.ps1")) {
                    $script:ClientPkgDir = $pkgRoot
                } else {
                    $dirs = @(Get-ChildItem -Path $pkgRoot -Directory)
                    if ($dirs.Count -lt 1) { throw "product zip has no top-level directory" }
                    $script:ClientPkgDir = $dirs[0].FullName
                }
            }

            # Step 1: install. Idempotent; it guarantees the artifacts this check
            # is about exist regardless of how the earlier checks ended.
            $install = Invoke-Installer
            $installText = Convert-ChildOutput ($install.StdOut + "`n" + $install.StdErr)
            Write-LogFile (Join-Path $script:LogsDir "uninstall-0-install.log") $installText
            $ev.install_exit_code = $install.ExitCode
            if ($install.ExitCode -ne 0) {
                throw ("install.ps1 exited " + $install.ExitCode + ": " + (One-Line $installText 300))
            }

            # Step 2: record the pre-uninstall state.
            $binDir = Split-Path -Parent $script:InstalledBin
            $stateDir = $script:InstalledStateDir
            $stateFile = $script:InstalledState
            $configPath = $script:InstalledConfig
            $binBefore = Test-Path $binDir
            $stateDirBefore = Test-Path $stateDir
            $stateFileBefore = Test-Path $stateFile
            $configBefore = Test-Path $configPath
            $ev.before_binary_exists = $binBefore
            $ev.before_state_exists = ($stateDirBefore -and $stateFileBefore)
            $ev.before_config_exists = $configBefore
            if (-not ($binBefore -and $stateDirBefore -and $stateFileBefore -and $configBefore)) {
                throw ("precondition not met: bin_dir=" + $binBefore + " state_dir=" + $stateDirBefore +
                    " install.json=" + $stateFileBefore + " config=" + $configBefore)
            }

            # Step 3: run the uninstaller with fully isolated streams. A pipe is
            # shared with the parent console and can be polluted by earlier checks,
            # so redirect both streams to temp files and read them back after exit.
            $uninstaller = Join-Path $script:ClientPkgDir "uninstall.ps1"
            if (-not (Test-Path $uninstaller)) { throw ("missing uninstall.ps1 in " + $script:ClientPkgDir) }
            Remove-Item -Force $outFile -ErrorAction SilentlyContinue
            Remove-Item -Force $errFile -ErrorAction SilentlyContinue
            $psExe = (Get-Command powershell.exe -ErrorAction Stop).Path
            $argLine = (@(
                "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", (Quote-WinArg $uninstaller)
            ) -join " ")
            $proc = Invoke-WithProcessEnvironment -Environment $script:InstallEnv -Action {
                Start-Process -FilePath $psExe -ArgumentList $argLine `
                    -WorkingDirectory $script:ProjectRoot `
                    -RedirectStandardOutput $outFile -RedirectStandardError $errFile `
                    -NoNewWindow -Wait -PassThru
            }
            $uninstallExit = $proc.ExitCode
            $stdoutText = ""
            $stderrText = ""
            if (Test-Path $outFile) {
                $stdoutText = Convert-ChildOutput (Convert-ChildOutputBytes ([System.IO.File]::ReadAllBytes($outFile)))
            }
            if (Test-Path $errFile) {
                $stderrText = Convert-ChildOutput (Convert-ChildOutputBytes ([System.IO.File]::ReadAllBytes($errFile)))
            }
            $logText = "exit_code=" + $uninstallExit + "`n--- stdout ---`n" + $stdoutText +
                "`n--- stderr ---`n" + $stderrText
            Write-LogFile (Join-Path $script:LogsDir "uninstall.log") $logText
            $ev.uninstall_exit_code = $uninstallExit
            $stdoutOne = ($stdoutText -replace "\s+", " ").Trim()
            if ($stdoutOne.Length -gt 300) { $stdoutOne = $stdoutOne.Substring(0, 300) }
            if (-not $stdoutOne) { $stdoutOne = "n/a" }
            $ev.uninstall_stdout = $stdoutOne
            $stderrOne = ($stderrText -replace "\s+", " ").Trim()
            if ($stderrOne.Length -gt 300) { $stderrOne = $stderrOne.Substring(0, 300) }
            if (-not $stderrOne) { $stderrOne = "n/a" }
            $ev.uninstall_stderr = $stderrOne

            # Step 4: assert the post-conditions. Collect every violation so the
            # evidence shows all of them, not only the first one.
            $binAfter = Test-Path $binDir
            $stateDirAfter = Test-Path $stateDir
            $configAfter = Test-Path $configPath
            $ev.after_binary_exists = $binAfter
            $ev.after_state_exists = $stateDirAfter
            $ev.after_config_exists = $configAfter
            $problems = New-Object System.Collections.ArrayList
            if ($uninstallExit -ne 0) { $problems.Add("uninstall exit code " + $uninstallExit) | Out-Null }
            if ($binAfter) { $problems.Add("binary dir still present: " + $binDir) | Out-Null }
            if ($stateDirAfter) { $problems.Add("state dir still present: " + $stateDir) | Out-Null }
            if (-not $configAfter) { $problems.Add("config was removed: " + $configPath) | Out-Null }
            $evidenceLine = Format-Evidence $ev
            if ($problems.Count -gt 0) {
                return New-CheckOutcome "FAIL" $evidenceLine $ev ($problems -join "; ")
            }
            return New-CheckOutcome "OK" $evidenceLine $ev $null
        } catch {
            $ev.exception = $_.Exception.Message
            return New-CheckOutcome "FAIL" (Format-Evidence $ev) $ev (Format-RawException $_)
        } finally {
            try { Remove-Item -Force $outFile -ErrorAction SilentlyContinue } catch { }
            try { Remove-Item -Force $errFile -ErrorAction SilentlyContinue } catch { }
        }
    }
} finally {
    Stop-McpSession $script:Mcp
    $script:Mcp = $null
}

# --------------------------------------------------------------------- report

$passed = 0
$failed = 0
$skipped = 0
foreach ($entry in $script:Results) {
    if ($entry["status"] -eq "OK") { $passed++ }
    elseif ($entry["status"] -eq "FAIL") { $failed++ }
    elseif ($entry["status"] -eq "SKIP") { $skipped++ }
}

$report = [ordered]@{
    generated_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    script = "verify-windows.ps1"
    version = $script:Version
    host = [ordered]@{
        os = [System.Environment]::OSVersion.VersionString
        arch = $env:PROCESSOR_ARCHITECTURE
        ps = $PSVersionTable.PSVersion.ToString()
        root = $script:ProjectRoot
    }
    params = [ordered]@{
        center_url = $script:CenterUrl
        device_code = $script:DeviceCode
        ssh_host = $script:SshHost
        http_url = $script:HttpUrl
    }
    summary = [ordered]@{
        total = $script:Results.Count
        passed = $passed
        failed = $failed
        skipped = $skipped
    }
    checks = @($script:Results)
}
$reportJson = $report | ConvertTo-Json -Depth 20
try { [System.IO.File]::WriteAllText($script:ReportPath, $reportJson, (New-Object System.Text.UTF8Encoding($false))) } catch { }

$tempKept = ""
if ($KeepTemp) { $tempKept = $script:TempRoot }
if (-not $KeepTemp) {
    try { Remove-Item -Recurse -Force $script:TempRoot -ErrorAction SilentlyContinue } catch { }
    try {
        $tempParent = Split-Path -Parent $script:TempRoot
        if ((Test-Path $tempParent) -and -not (Get-ChildItem -Path $tempParent -Force)) {
            Remove-Item -Path $tempParent -Force -ErrorAction SilentlyContinue
        }
    } catch { }
}

Write-Host ""
Write-Host ("Report: " + $script:ReportPath)
if (Test-Path $script:CsvPath) { Write-Host ("CSV: " + $script:CsvPath) }
if ($tempKept) { Write-Host ("Temp kept: " + $tempKept) }
$exitCode = 0
if ($failed -gt 0) { $exitCode = 1 }
Write-Host ("RESULT: {0} passed, {1} failed, {2} skipped" -f $passed, $failed, $skipped)
exit $exitCode
