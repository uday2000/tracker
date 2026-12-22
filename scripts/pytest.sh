#!/usr/bin/env bash
# The whole pytest suite. Speed tests run alone at the end: beside other tests they share a
# processor core and measure that instead of the app. Work-stealing keeps workers busy when
# test modules have uneven runtimes; duration reporting makes future hotspots visible.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

status=0
uv run pytest -n auto --dist worksteal -m "not speed" || status=1
uv run pytest -m speed || status=1
exit "$status"
