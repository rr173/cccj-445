#!/usr/bin/env bash
# Re-runnable offline gate admission demo wrapper.
# Usage: ./examples/demo_offline_gate.sh [--port PORT] [--no-restart-center]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/demo_offline_gate.py" "$@"
