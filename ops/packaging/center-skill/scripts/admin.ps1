# CogLink center admin helper (Windows / PowerShell).
# Usage:
#   $env:COGLINK_CENTER="https://center.example.com:10083"
#   $env:COGLINK_ADMIN_USER="admin"; $env:COGLINK_ADMIN_PASSWORD="***"
#   .\admin.ps1 login
#   .\admin.ps1 overview
#   .\admin.ps1 GET /api/v1/admin/kb/draft
#   .\admin.ps1 POST /api/v1/admin/kb/releases '{"summary":"note"}'
param(
    [Parameter(Mandatory = $true)][string]$Command,
    [string]$Path,
    [string]$Body
)

$ErrorActionPreference = "Stop"
# 自签证书：本入口由 edge-nginx 终止 TLS，证书是自签的
[System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
[System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
$Center = if ($env:COGLINK_CENTER) { $env:COGLINK_CENTER.TrimEnd('/') } else { "https://center.example.com:10083" }
$StateDir = if ($env:COGLINK_ADMIN_STATE) { $env:COGLINK_ADMIN_STATE } else { Join-Path $env:USERPROFILE ".coglink-admin" }
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
$SessionFile = Join-Path $StateDir "session.xml"
$CsrfFile = Join-Path $StateDir "csrf.txt"

function Get-Csrf {
    if (Test-Path $CsrfFile) { return (Get-Content $CsrfFile -Raw).Trim() }
    return ""
}

function Invoke-Center {
    param([string]$Method, [string]$RequestPath, [string]$Json)
    if (-not (Test-Path $SessionFile)) { throw "not logged in: run '$PSCommandPath login' first" }
    $session = Import-Clixml $SessionFile
    $headers = @{ "X-CSRF-Token" = (Get-Csrf) }
    $params = @{
        Uri = "$Center$RequestPath"
        Method = $Method
        WebSession = $session
        Headers = $headers
        UseBasicParsing = $true
    }
    if ($Json) {
        $params["ContentType"] = "application/json"
        $params["Body"] = [System.Text.Encoding]::UTF8.GetBytes($Json)
    }
    try {
        $response = Invoke-WebRequest @params
        $response.Content
    } catch {
        if ($_.Exception.Response) {
            $reader = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
            $reader.ReadToEnd()
        } else { throw }
    }
}

switch ($Command.ToLower()) {
    "login" {
        if (-not $env:COGLINK_ADMIN_USER -or -not $env:COGLINK_ADMIN_PASSWORD) {
            throw "set COGLINK_ADMIN_USER and COGLINK_ADMIN_PASSWORD first"
        }
        $body = @{ username = $env:COGLINK_ADMIN_USER; password = $env:COGLINK_ADMIN_PASSWORD } | ConvertTo-Json
        $response = Invoke-WebRequest -Uri "$Center/api/v1/admin/session" -Method POST `
            -ContentType "application/json" -Body $body -SessionVariable session -UseBasicParsing
        $session | Export-Clixml $SessionFile
        $payload = $response.Content | ConvertFrom-Json
        Set-Content -Path $CsrfFile -Value $payload.csrf_token -NoNewline -Encoding ASCII
        Write-Host "login ok, session saved"
    }
    "ping" {
        Invoke-Center -Method GET -RequestPath "/api/v1/admin/me"
    }
    "overview" { Invoke-Center -Method GET -RequestPath "/api/v1/admin/overview" }
    "publish" {
        $json = @{ summary = $Body } | ConvertTo-Json
        Invoke-Center -Method POST -RequestPath "/api/v1/admin/kb/releases" -Json $json
    }
    "create-node" {
        $json = @{ name = $Path } | ConvertTo-Json
        Invoke-Center -Method POST -RequestPath "/api/v1/admin/kb/nodes" -Json $json
    }
    "get" { Invoke-Center -Method GET -RequestPath $Path }
    "post" { Invoke-Center -Method POST -RequestPath $Path -Json $Body }
    "put" { Invoke-Center -Method PUT -RequestPath $Path -Json $Body }
    "delete" { Invoke-Center -Method DELETE -RequestPath $Path }
    default { throw "usage: admin.ps1 {login|ping|overview|publish|create-node|get|post|put|delete} [path] [json]" }
}
