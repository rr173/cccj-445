#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
DB="${DB:-audioguide.db}"

exec python3 "$SCRIPT_DIR/server.py" --host "$HOST" --port "$PORT" --db "$DB" "$@"
