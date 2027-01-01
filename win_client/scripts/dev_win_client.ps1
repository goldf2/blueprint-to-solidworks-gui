#Requires -Version 5.1
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WinClientDir = Split-Path -Parent $ScriptDir
$RepoRoot = Split-Path -Parent $WinClientDir

$env:BP2SW_REPO_ROOT = $RepoRoot

if (-not $env:BP2SW_PYTHON) {
    $VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path $VenvPython) {
        $env:BP2SW_PYTHON = $VenvPython
    }
}

Write-Host "[SW Studio] Repo root: $env:BP2SW_REPO_ROOT"
if ($env:BP2SW_PYTHON) {
    Write-Host "[SW Studio] Python: $env:BP2SW_PYTHON"
}

Push-Location $WinClientDir
try {
    if (-not (Test-Path (Join-Path $WinClientDir "node_modules"))) {
        Write-Host "[SW Studio] Installing npm dependencies..."
        npm install
        if ($LASTEXITCODE -ne 0) {
            throw "npm install failed with exit code $LASTEXITCODE"
        }
    }
    Write-Host "[SW Studio] Starting Tauri dev client..."
    npx tauri dev
    if ($LASTEXITCODE -ne 0) {
        throw "tauri dev failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}
