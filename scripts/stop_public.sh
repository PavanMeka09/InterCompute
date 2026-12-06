#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIDS_FILE="$ROOT/data/public-live/pids"

if [[ -f "$PIDS_FILE" ]]; then
  while read -r pid; do
    [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
  done < "$PIDS_FILE"
  rm -f "$PIDS_FILE"
  echo "Stopped InterCompute public services."
else
  echo "No running PID file found at $PIDS_FILE."
fi
