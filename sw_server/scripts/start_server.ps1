param(
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8765,
    [string]$Token = "",
    [ValidateRange(1, 4)]
    [int]$Parallel = 1,
    [switch]$NoHeadless,
    [string]$ExePath = ""
)

$ErrorActionPreference = "Stop"

$SwServerDir = Split-Path -Parent $PSScriptRoot
$RepoRoot = Split-Path -Parent $SwServerDir
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

function Get-SuggestedLanIP {
    try {
        $candidates = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object {
                $_.IPAddress -notlike "127.*" -and
                $_.IPAddress -notlike "169.254.*" -and
                $_.IPAddress -notlike "198.18.*" -and
                $_.IPAddress -notlike "198.19.*" -and
                $_.IPAddress -ne "0.0.0.0"
            } |
            Sort-Object -Property @{
                Expression = {
                    if ($_.IPAddress -like "192.168.*") { 0 }
                    elseif ($_.IPAddress -like "10.*") { 1 }
                    elseif ($_.IPAddress -match "^172\.(1[6-9]|2[0-9]|3[0-1])\.") { 2 }
                    else { 3 }
                }
            } |
            Select-Object -ExpandProperty IPAddress -First 1
        if ($candidates) {
            return [string]$candidates
        }
    } catch {
        # Fallback to loopback if network query fails
    }
    return "127.0.0.1"
}

$LaunchMode = ""
$Runner = ""
if ($ExePath) {
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
        throw "Specified -ExePath not found: $ExePath"
    }
    $LaunchMode = "exe"
    $Runner = (Resolve-Path -LiteralPath $ExePath).Path
} else {
    $ExeCandidates = @(
        (Join-Path $RepoRoot "SWModelingServer.exe"),
        (Join-Path $SwServerDir "SWModelingServer.exe"),
        (Join-Path $RepoRoot "dist\SWModelingServer\SWModelingServer.exe"),
        (Join-Path $RepoRoot "dist\SWModelingServer.exe")
    )
    foreach ($cand in $ExeCandidates) {
        if (Test-Path -LiteralPath $cand -PathType Leaf) {
            $LaunchMode = "exe"
            $Runner = $cand
            break
        }
    }
    if (-not $LaunchMode -and (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        $LaunchMode = "python"
        $Runner = $VenvPython
    }
}

if (-not $LaunchMode) {
    throw "Neither SWModelingServer.exe nor .venv\Scripts\python.exe was found. Pass -ExePath explicitly."
}

$LanIP = Get-SuggestedLanIP
$DisplayHost = if ($BindHost -in @("0.0.0.0", "::")) { $LanIP } else { $BindHost }
$DisplayUrl = "http://${DisplayHost}:${Port}"

$ServerArgs = @("--host", $BindHost, "--port", [string]$Port)
if (-not $NoHeadless) {
    $ServerArgs += "--headless"
}
if ($Parallel -gt 1) {
    if ($NoHeadless) {
        Write-Warning "Parallel > 1 requires headless mode for isolated SolidWorks instances; server will clamp parallel to 1."
    }
    $ServerArgs += @("--parallel", [string]$Parallel)
}
if ($Token) {
    $ServerArgs += @("--token", $Token)
}

Write-Host "=============================================================="
Write-Host "Standalone SolidWorks Modeling Server (sw_server v1.1)"
Write-Host "=============================================================="
Write-Host "Runner   : $Runner"
Write-Host "Bind     : ${BindHost}:${Port}"
Write-Host "LAN URL  : $DisplayUrl"
Write-Host "Headless : $(-not $NoHeadless)"
Write-Host "Parallel : $Parallel"
Write-Host ""
Write-Host "If clients cannot connect, run this once in an elevated PowerShell:"
Write-Host "  New-NetFirewallRule -DisplayName `"BP2SW Standalone SW Server`" -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow"
Write-Host ""
Write-Host "Pairing hint for Mac / remote client (paste in Remote SW Control Center):"
if ($Token) {
    Write-Host "  {`"url`":`"$DisplayUrl`",`"token`":`"$Token`"}"
} else {
    Write-Host "  Copy the auto-generated Bearer Token printed below, then pair with:"
    Write-Host "  {`"url`":`"$DisplayUrl`",`"token`":`"<PRINTED_TOKEN>`"}"
}
Write-Host "=============================================================="
Write-Host ""

if ($LaunchMode -eq "python") {
    Push-Location $RepoRoot
    try {
        & $Runner -m sw_server @ServerArgs
    } finally {
        Pop-Location
    }
} else {
    & $Runner @ServerArgs
}
exit $LASTEXITCODE
