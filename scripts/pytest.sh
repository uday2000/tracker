#!/usr/bin/env bash
# Run the complete pytest suite. CI may divide non-speed tests into deterministic shards;
# speed tests still run alone, once per timezone, so concurrent tests cannot distort timings.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

shard_count="${CHAVANNI_TEST_SHARD_COUNT:-1}"
shard_index="${CHAVANNI_TEST_SHARD_INDEX:-0}"
if ! [[ "$shard_count" =~ ^[1-9][0-9]*$ && "$shard_index" =~ ^[0-9]+$ ]] ||
   (( shard_index >= shard_count )); then
  echo "Invalid test shard: index=$shard_index count=$shard_count" >&2
  exit 2
fi

status=0
uv run pytest -n auto --dist worksteal -m "not speed" || status=1

if (( shard_index == 0 )); then
  CHAVANNI_TEST_SHARD_COUNT=1 CHAVANNI_TEST_SHARD_INDEX=0 uv run pytest -m speed || status=1
else
  echo "Speed tests run on shard 0 only (once for this timezone)."
fi

exit "$status"
