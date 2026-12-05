#!/usr/bin/env python3
"""Convenience entry point for the offline-capable gate terminal.

Examples:
    python3 gate_terminal.py init --db data/t1.db --terminal-id term_t1 \\
        --gate-id gate_g1 --center http://127.0.0.1:8000
    python3 gate_terminal.py checkin --db data/t1.db --auth-id auth_xxx \\
        --regular 2 --wheelchair 1 --request-id req-001
    python3 gate_terminal.py sync --db data/t1.db --center http://127.0.0.1:8000

The full command list is available via ``python3 gate_terminal.py --help``.
The same entry is also available as ``python3 -m audioguide.gate_terminal``.
"""

from audioguide.gate_terminal import main

if __name__ == "__main__":
    raise SystemExit(main())
