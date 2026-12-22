@echo off
setlocal
cd /d "%~dp0"

where uv >nul 2>nul
if errorlevel 1 (
  echo uv is missing. Run scripts\dev-setup.ps1 after installing the prerequisites.
  pause
  exit /b 1
)
where pnpm >nul 2>nul
if errorlevel 1 (
  echo pnpm is missing. Run scripts\dev-setup.ps1 first.
  pause
  exit /b 1
)

start "Chavanni API - 8765" powershell -NoExit -ExecutionPolicy Bypass -Command "$env:CHAVANNI_COOKIE_SECURE='0'; Set-Location '%CD%'; uv run chavanni web --host 127.0.0.1 --port 8765"
start "Chavanni frontend - 5173" powershell -NoExit -ExecutionPolicy Bypass -Command "Set-Location '%CD%'; pnpm --dir frontend dev -- --host 127.0.0.1"
timeout /t 3 /nobreak >nul
start "" "http://localhost:5173"
echo.
echo Chavanni development servers started in two PowerShell windows.
echo Frontend: http://localhost:5173
echo API:      http://127.0.0.1:8765
echo Close both server windows when you finish.
endlocal
