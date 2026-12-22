$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Require-Command([string]$Name, [string]$InstallHint) {
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "$Name was not found. $InstallHint"
    }
}

Require-Command "git" "Install Git for Windows: https://git-scm.com/download/win"
Require-Command "uv" "Install uv: https://docs.astral.sh/uv/getting-started/installation/"
Require-Command "node" "Install Node.js 24 LTS: https://nodejs.org/"

$NodeVersion = (& node --version).Trim()
if ($NodeVersion -notmatch '^v(24|25|26)\.') {
    throw "Tracker frontend requires Node.js 24 or newer. Detected $NodeVersion. Install Node.js 24 LTS."
}

Write-Host "Installing Python dependencies (including development tools)..."
uv sync --python 3.12 --dev
if ($LASTEXITCODE -ne 0) { throw "uv sync failed." }

Write-Host "Preparing the pinned pnpm version..."
corepack enable
if ($LASTEXITCODE -ne 0) { throw "Could not enable Corepack. Try running PowerShell as your user or enable Corepack manually." }
corepack prepare pnpm@12.29.0 --activate
if ($LASTEXITCODE -ne 0) { throw "Could not activate pnpm 12.29.0." }

Write-Host "Installing frontend dependencies..."
pnpm --dir frontend install --frozen-lockfile
if ($LASTEXITCODE -ne 0) { throw "Frontend dependency installation failed." }

Write-Host ""
Write-Host "Development setup complete."
Write-Host "Run .\dev.bat from the repository root to start the API and Vite development server."
