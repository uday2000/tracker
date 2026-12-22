#!/usr/bin/env bash
set -euo pipefail

# Codespaces terminates HTTPS at its forwarding proxy. Keep the backend private
# to the codespace and let Vite proxy /api requests through the forwarded frontend.
if pgrep -f "chavanni web --host 0.0.0.0 --port 8765" >/dev/null 2>&1; then
  exit 0
fi

mkdir -p .codespace-logs
(
  export CHAVANNI_COOKIE_SECURE=0
  uv run chavanni web --host 0.0.0.0 --port 8765
) >.codespace-logs/api.log 2>&1 &
echo $! > .codespace-logs/api.pid

(
  pnpm --dir frontend dev -- --host 0.0.0.0
) >.codespace-logs/frontend.log 2>&1 &
echo $! > .codespace-logs/frontend.pid

echo "Tracker development services starting."
echo "Frontend log: .codespace-logs/frontend.log"
echo "Backend log:  .codespace-logs/api.log"
