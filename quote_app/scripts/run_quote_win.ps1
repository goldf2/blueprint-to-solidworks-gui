param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ForwardArgs
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path

$ExeCandidates = @(
    (Join-Path $ScriptDir "MfgQuoteStudio.exe"),
    (Join-Path $RepoRoot "dist\MfgQuoteStudio\MfgQuoteStudio.exe")
)

foreach ($Exe in $ExeCandidates) {
    if (Test-Path -LiteralPath $Exe) {
        & $Exe @ForwardArgs
        exit $LASTEXITCODE
    }
}

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "MfgQuoteStudio.exe or .venv\Scripts\python.exe not found under $RepoRoot"
}

Push-Location $RepoRoot
try {
    & $VenvPython -m mfg_quote @ForwardArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
