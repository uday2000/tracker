[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    Write-Host "Running complete Python test suite..."
    & uv run pytest -n auto --dist worksteal -m "not speed"
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }

    # Speed benchmarks run separately so parallel test workers do not distort timings.
    & uv run pytest -m speed
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
