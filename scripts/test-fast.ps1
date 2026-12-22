[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $PytestArgs
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    if (-not $PytestArgs -or $PytestArgs.Count -eq 0) {
        $PytestArgs = @("tests")
    }

    Write-Host "Running fast Python tests (excluding processor-speed benchmarks)..."
    & uv run pytest -n auto --dist worksteal -m "not speed" @PytestArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
