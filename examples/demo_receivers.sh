#!/usr/bin/env bash
# Re-runnable cross-desk hearing-receiver borrow/return demo wrapper.
# Usage: ./examples/demo_receivers.sh [--port PORT] [--no-restart]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/demo_receivers.py" "$@"
