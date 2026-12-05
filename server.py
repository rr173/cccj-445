#!/usr/bin/env python3
"""Convenience entry point for the volunteer narration handoff backend.

Run:
    python3 server.py --host 127.0.0.1 --port 8000 --db data/audioguide.db
"""

from audioguide.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
