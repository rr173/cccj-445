"""Command-line entry point: python -m audioguide --host 127.0.0.1 --port 8000."""

from __future__ import annotations

import argparse
import signal
import threading

from .http_api import create_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="区域志愿讲解接续本地 HTTP 后端")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8000, help="监听端口，默认 8000")
    parser.add_argument("--db", default="audioguide.db", help="SQLite 数据库路径，默认 ./audioguide.db")
    args = parser.parse_args(argv)

    server = create_server(args.host, args.port, args.db)
    print(f"Volunteer guide backend listening on http://{args.host}:{args.port} (db={args.db})")
    print("Health: GET /healthz; API index: GET /")

    stop = {"value": False}

    def _handle_signal(signum: int, frame: object) -> None:  # pragma: no cover
        stop["value"] = True
        # shutdown() must run off the serve_forever thread (the main thread
        # here), otherwise it waits for itself and deadlocks.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        server.shutdown()
        bookings = getattr(server, "bookings", None)
        if bookings is not None:
            bookings.stop_sweeper()
        server.server_close()
        db = getattr(server, "db", None)
        if db is not None:
            db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
