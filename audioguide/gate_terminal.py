"""Offline-capable museum gate terminal.

This is the terminal-side entry point for the offline ticket-verification
flow.  It keeps its own SQLite database next to the gate and works without
any connection to the center:

* ``pull``   -- fetch authorization slices bound to this terminal (online);
* ``checkin``-- register a batch of regular/wheelchair admissions by booking
                number; the record is committed to local SQLite *before* the
                operator gets a receipt, and the two seat types are checked
                against the local authorization simultaneously;
* ``seal``   -- at shift handover, freeze an authorization's records into a
                seal manifest and refuse any further release on it;
* ``sync``   -- when the link returns, upload record batches and seal
                manifests (order/duplicates are handled by the center) and
                pull refreshed authorization status;
* ``status`` -- local ledger: quotas, used/remaining, sealed state and
                pending uploads (works fully offline);
* ``serve``  -- optional localhost HTTP kiosk API wrapping the same store.

Every CLI invocation is a new process opening the same database file, so a
terminal restart simply continues with the persisted records.

Examples
--------
    python3 -m audioguide.gate_terminal init \\
        --db data/t1.db --terminal-id term_g1 --gate-id gate_g1 \\
        --center http://127.0.0.1:8000
    python3 -m audioguide.gate_terminal pull --db data/t1.db
    python3 -m audioguide.gate_terminal checkin --db data/t1.db \\
        --auth-id auth_xxx --regular 2 --wheelchair 1 --request-id req-001
    python3 -m audioguide.gate_terminal status --db data/t1.db
    python3 -m audioguide.gate_terminal seal --db data/t1.db --auth-id auth_xxx
    python3 -m audioguide.gate_terminal sync --db data/t1.db
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .admissions import record_content_hash
from .domain import new_id, now_iso, parse_time

TERMINAL_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS terminal_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS terminal_auths (
    auth_id TEXT PRIMARY KEY,
    center_payload_json TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    regular_quota INTEGER NOT NULL,
    wheelchair_quota INTEGER NOT NULL,
    center_status TEXT,
    sealed INTEGER NOT NULL DEFAULT 0,
    seal_id TEXT,
    sealed_at TEXT,
    seal_manifest_json TEXT,
    seal_uploaded INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS terminal_releases (
    release_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    auth_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    regular_count INTEGER NOT NULL,
    wheelchair_count INTEGER NOT NULL,
    occurred_at TEXT,
    created_at TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    sync_state TEXT NOT NULL DEFAULT 'pending',
    synced_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_term_rel_auth ON terminal_releases(auth_id);
CREATE INDEX IF NOT EXISTS idx_term_rel_sync ON terminal_releases(sync_state);
"""


class TerminalError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2,
                 details: dict[str, Any] | None = None, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = details or {}
        self.http_status = http_status


class CenterUnreachable(Exception):
    pass


# --------------------------------------------------------------------- store
class TerminalStore:
    """Durable local terminal ledger.  All mutations commit before return."""

    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(TERMINAL_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM terminal_meta WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO terminal_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self.conn.commit()

    def config(self) -> dict[str, str | None]:
        return {
            "terminal_id": self.get_meta("terminal_id"),
            "gate_id": self.get_meta("gate_id"),
            "center_url": self.get_meta("center_url"),
        }

    # auths
    def upsert_auth_bundle(self, payload: dict[str, Any]) -> None:
        aid = str(payload["auth_id"])
        immutable = {
            "booking_id": str(payload["booking_id"]),
            "session_id": str(payload["session_id"]),
            "gate_id": str(payload["gate_id"]),
            "terminal_id": str(payload["terminal_id"]),
            "regular_quota": int(payload["regular_quota"]),
            "wheelchair_quota": int(payload["wheelchair_quota"]),
        }
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM terminal_auths WHERE auth_id=?", (aid,)
            ).fetchone()
            if row is not None:
                for key, value in immutable.items():
                    if row[key] != value:
                        raise TerminalError(
                            "terminal_auth_conflict",
                            f"本地授权 {aid} 的不可变内容与中心下发不一致（{key}），拒绝覆盖",
                            exit_code=3, http_status=409,
                            details={"auth_id": aid, "field": key,
                                     "local": row[key], "center": value},
                        )
            self.conn.execute(
                """
                INSERT INTO terminal_auths(auth_id,center_payload_json,booking_id,session_id,gate_id,
                    terminal_id,regular_quota,wheelchair_quota,center_status,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(auth_id) DO UPDATE SET
                    center_payload_json=excluded.center_payload_json,
                    center_status=excluded.center_status,
                    updated_at=excluded.updated_at
                """,
                (aid, json.dumps(payload, ensure_ascii=False, default=str),
                 immutable["booking_id"], immutable["session_id"], immutable["gate_id"],
                 immutable["terminal_id"], immutable["regular_quota"], immutable["wheelchair_quota"],
                 payload.get("status"), now_iso()),
            )
            self.conn.commit()

    def list_auths(self, auth_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM terminal_auths"
        params: tuple[Any, ...] = ()
        if auth_id:
            sql += " WHERE auth_id=?"
            params = (auth_id,)
        sql += " ORDER BY updated_at, auth_id"
        rows = [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        for row in rows:
            row["used_regular"] = self.used_counts(row["auth_id"])["regular"]
            row["used_wheelchair"] = self.used_counts(row["auth_id"])["wheelchair"]
            row["remaining_regular"] = int(row["regular_quota"]) - row["used_regular"]
            row["remaining_wheelchair"] = int(row["wheelchair_quota"]) - row["used_wheelchair"]
            row["pending_records"] = self.conn.execute(
                "SELECT COUNT(*) AS n FROM terminal_releases WHERE auth_id=? AND sync_state='pending'",
                (row["auth_id"],),
            ).fetchone()["n"]
            row["uploaded_records"] = self.conn.execute(
                "SELECT COUNT(*) AS n FROM terminal_releases WHERE auth_id=? AND sync_state<>'pending'",
                (row["auth_id"],),
            ).fetchone()["n"]
            if row.get("seal_manifest_json"):
                row["seal_manifest"] = json.loads(row["seal_manifest_json"])
        return rows

    def get_auth(self, auth_id: str) -> dict[str, Any]:
        rows = self.list_auths(auth_id)
        if not rows:
            raise TerminalError("auth_not_local",
                                f"终端本地没有授权 {auth_id}，请先在联网时执行 pull",
                                exit_code=2, http_status=404)
        return rows[0]

    def resolve_auth(self, auth_id: str | None, booking_id: str | None,
                     session_id: str | None) -> dict[str, Any]:
        if auth_id:
            return self.get_auth(auth_id)
        if not booking_id or not session_id:
            raise TerminalError("missing_auth_selector",
                                "请用 --auth-id 指定授权，或同时提供 --booking-id 与 --session-id",
                                exit_code=2)
        rows = [a for a in self.list_auths()
                if a["booking_id"] == str(booking_id) and a["session_id"] == str(session_id)]
        if not rows:
            raise TerminalError("auth_not_local",
                                f"本地没有报名 {booking_id} 在站 {session_id} 的授权，请先 pull",
                                exit_code=2, http_status=404)
        if len(rows) > 1:
            raise TerminalError("multiple_local_auths",
                                "该团该站在本终端有多条授权，请用 --auth-id 指定",
                                exit_code=2,
                                details={"auth_ids": [a["auth_id"] for a in rows]})
        return rows[0]

    def used_counts(self, auth_id: str) -> dict[str, int]:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(regular_count),0) AS r, COALESCE(SUM(wheelchair_count),0) AS w "
            "FROM terminal_releases WHERE auth_id=?",
            (auth_id,),
        ).fetchone()
        return {"regular": int(row["r"]), "wheelchair": int(row["w"])}

    # releases
    def checkin(self, *, auth_id: str | None, booking_id: str | None, session_id: str | None,
                regular: int, wheelchair: int, request_id: str | None,
                occurred_at: str | None) -> dict[str, Any]:
        if isinstance(regular, bool) or not isinstance(regular, int) or regular < 0:
            raise TerminalError("invalid_counts", "--regular 必须是非负整数")
        if isinstance(wheelchair, bool) or not isinstance(wheelchair, int) or wheelchair < 0:
            raise TerminalError("invalid_counts", "--wheelchair 必须是非负整数")
        if regular + wheelchair <= 0:
            raise TerminalError("invalid_counts", "一次放行的普通席与轮椅位不能同时为 0")
        if occurred_at:
            parse_time(occurred_at, "--at")

        auth = self.resolve_auth(auth_id, booking_id, session_id)
        aid = auth["auth_id"]
        if int(auth["sealed"]) == 1:
            raise TerminalError(
                "auth_sealed",
                f"授权 {aid} 已在退班时封存，终端已停止使用它办理放行",
                exit_code=2, http_status=409,
                details={"auth_id": aid, "seal_id": auth.get("seal_id"),
                         "sealed_at": auth.get("sealed_at")},
            )

        req_id = str(request_id) if request_id else new_id("req")
        with self.lock:
            existing = self.conn.execute(
                "SELECT * FROM terminal_releases WHERE request_id=?", (req_id,)
            ).fetchone()
            if existing is not None:
                same = (existing["auth_id"] == aid
                        and int(existing["regular_count"]) == regular
                        and int(existing["wheelchair_count"]) == wheelchair
                        and (booking_id is None or existing["booking_id"] == str(booking_id))
                        and (session_id is None or existing["session_id"] == str(session_id)))
                if same:
                    record = dict(existing)
                    return {
                        "ok": True, "replayed": True,
                        "request_id": req_id,
                        "release": self._release_public(record),
                        "remaining": self._remaining(aid),
                        "message": "同一放行请求重送，返回原记录",
                    }
                raise TerminalError(
                    "terminal_request_conflict",
                    "同一放行请求号重送但内容（授权或人数）已改变，已拒绝",
                    exit_code=2, http_status=409,
                    details={"request_id": req_id,
                             "existing_release_id": existing["release_id"],
                             "existing": self._release_public(dict(existing)),
                             "incoming": {"auth_id": aid, "regular_count": regular,
                                          "wheelchair_count": wheelchair}},
                )

            used = self.used_counts(aid)
            if (used["regular"] + regular > int(auth["regular_quota"])
                    or used["wheelchair"] + wheelchair > int(auth["wheelchair_quota"])):
                raise TerminalError(
                    "terminal_quota_exceeded",
                    "本地授权余量不足：本次普通席与轮椅位必须同时有足额授权，记录未写入",
                    exit_code=2, http_status=409,
                    details={"auth_id": aid,
                             "quota_regular": int(auth["regular_quota"]),
                             "quota_wheelchair": int(auth["wheelchair_quota"]),
                             "used_regular": used["regular"],
                             "used_wheelchair": used["wheelchair"],
                             "remaining_regular": int(auth["regular_quota"]) - used["regular"],
                             "remaining_wheelchair": int(auth["wheelchair_quota"]) - used["wheelchair"],
                             "requested_regular": regular,
                             "requested_wheelchair": wheelchair},
                )

            release_id = f"rel_{new_id('x')[2:]}"
            created_at = now_iso()
            occ = occurred_at or created_at
            content = {
                "release_id": release_id, "auth_id": aid,
                "booking_id": auth["booking_id"], "session_id": auth["session_id"],
                "gate_id": auth["gate_id"], "terminal_id": auth["terminal_id"],
                "request_id": req_id, "regular_count": regular,
                "wheelchair_count": wheelchair, "occurred_at": occ, "created_at": created_at,
            }
            self.conn.execute(
                "INSERT INTO terminal_releases(release_id,request_id,auth_id,booking_id,session_id,"
                "gate_id,terminal_id,regular_count,wheelchair_count,occurred_at,created_at,"
                "payload_hash,sync_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (release_id, req_id, aid, auth["booking_id"], auth["session_id"],
                 auth["gate_id"], auth["terminal_id"], regular, wheelchair, occ, created_at,
                 record_content_hash(content), "pending"),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM terminal_releases WHERE release_id=?", (release_id,)
            ).fetchone()
            return {
                "ok": True, "replayed": False, "request_id": req_id,
                "release": self._release_public(dict(row)),
                "remaining": self._remaining(aid),
                "message": "放行记录已在终端本地持久化，可离线继续",
            }

    def _remaining(self, auth_id: str) -> dict[str, int]:
        auth = self.conn.execute(
            "SELECT regular_quota, wheelchair_quota FROM terminal_auths WHERE auth_id=?",
            (auth_id,),
        ).fetchone()
        used = self.used_counts(auth_id)
        return {"regular": int(auth["regular_quota"]) - used["regular"],
                "wheelchair": int(auth["wheelchair_quota"]) - used["wheelchair"]}

    @staticmethod
    def _release_public(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "release_id": row["release_id"],
            "request_id": row["request_id"],
            "auth_id": row["auth_id"],
            "booking_id": row["booking_id"],
            "session_id": row["session_id"],
            "gate_id": row["gate_id"],
            "terminal_id": row["terminal_id"],
            "regular_count": int(row["regular_count"]),
            "wheelchair_count": int(row["wheelchair_count"]),
            "occurred_at": row["occurred_at"],
            "created_at": row["created_at"],
            "sync_state": row["sync_state"],
        }

    def list_records(self, auth_id: str | None = None, pending_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM terminal_releases WHERE 1=1"
        params: list[Any] = []
        if auth_id:
            sql += " AND auth_id=?"
            params.append(auth_id)
        if pending_only:
            sql += " AND sync_state='pending'"
        sql += " ORDER BY rowid"
        return [self._release_public(dict(r)) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def mark_synced(self, release_ids: list[str], state: str) -> None:
        if not release_ids:
            return
        with self.lock:
            for rid in release_ids:
                self.conn.execute(
                    "UPDATE terminal_releases SET sync_state=?, synced_at=? WHERE release_id=?",
                    (state, now_iso(), rid),
                )
            self.conn.commit()

    # seals
    def seal_auth(self, auth_id: str) -> dict[str, Any]:
        auth = self.get_auth(auth_id)
        if int(auth["sealed"]) == 1 and auth.get("seal_manifest"):
            return auth["seal_manifest"]  # idempotent re-seal returns same manifest
        records = self.list_records(auth_id)
        seal_id = f"seal_{new_id('x')[2:]}"
        sealed_at = now_iso()
        manifest = {
            "schema": "museum-gate-seal/v1",
            "seal_id": seal_id,
            "auth_id": auth_id,
            "terminal_id": auth["terminal_id"],
            "gate_id": auth["gate_id"],
            "sealed_at": sealed_at,
            "release_ids": [r["release_id"] for r in records],
            "regular_total": sum(r["regular_count"] for r in records),
            "wheelchair_total": sum(r["wheelchair_count"] for r in records),
        }
        with self.lock:
            self.conn.execute(
                "UPDATE terminal_auths SET sealed=1, seal_id=?, sealed_at=?, seal_manifest_json=? "
                "WHERE auth_id=?",
                (seal_id, sealed_at, json.dumps(manifest, ensure_ascii=False), auth_id),
            )
            self.conn.commit()
        return manifest

    def seal_all(self) -> list[dict[str, Any]]:
        manifests = []
        for auth in self.list_auths():
            if int(auth["sealed"]) != 1:
                manifests.append(self.seal_auth(auth["auth_id"]))
        return manifests

    def get_manifest(self, auth_id: str) -> dict[str, Any]:
        auth = self.get_auth(auth_id)
        if not auth.get("seal_manifest"):
            raise TerminalError("not_sealed", f"授权 {auth_id} 尚未封存，请先执行 seal", exit_code=2)
        return auth["seal_manifest"]

    def mark_seal_uploaded(self, auth_id: str) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE terminal_auths SET seal_uploaded=1 WHERE auth_id=?", (auth_id,))
            self.conn.commit()

    def pending_seals(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT auth_id, seal_manifest_json FROM terminal_auths "
            "WHERE sealed=1 AND seal_uploaded=0 ORDER BY sealed_at, auth_id"
        ).fetchall()
        return [json.loads(r["seal_manifest_json"]) for r in rows]

    # upload batching
    def record_batches(self, auth_id: str | None, batch_size: int,
                       include_all: bool) -> list[list[dict[str, Any]]]:
        records = self.list_records(auth_id, pending_only=not include_all)
        return [records[i:i + batch_size] for i in range(0, len(records), batch_size)]

    def dashboard(self) -> dict[str, Any]:
        auths = self.list_auths()
        pending_records = sum(int(a["pending_records"]) for a in auths)
        pending_seals = len(self.pending_seals())
        return {
            "ok": True,
            "db": self.path,
            "config": self.config(),
            "auth_count": len(auths),
            "auths": [{
                "auth_id": a["auth_id"],
                "booking_id": a["booking_id"],
                "session_id": a["session_id"],
                "gate_id": a["gate_id"],
                "terminal_id": a["terminal_id"],
                "quota_regular": int(a["regular_quota"]),
                "quota_wheelchair": int(a["wheelchair_quota"]),
                "used_regular": a["used_regular"],
                "used_wheelchair": a["used_wheelchair"],
                "remaining_regular": a["remaining_regular"],
                "remaining_wheelchair": a["remaining_wheelchair"],
                "sealed": bool(a["sealed"]),
                "seal_id": a.get("seal_id"),
                "sealed_at": a.get("sealed_at"),
                "seal_uploaded": bool(a["seal_uploaded"]),
                "center_status": a.get("center_status"),
                "pending_records": a["pending_records"],
                "uploaded_records": a["uploaded_records"],
            } for a in auths],
            "pending_upload_records": pending_records,
            "pending_upload_seals": pending_seals,
            "server_time": now_iso(),
        }


# ------------------------------------------------------------------- client
class CenterClient:
    def __init__(self, base_url: str, timeout: float = 20.0) -> None:
        if not base_url:
            raise TerminalError("center_not_configured",
                                "未配置中心地址：请用 --center 或环境变量 CENTER_URL", exit_code=2)
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, body: dict[str, Any] | None = None
                ) -> tuple[int, dict[str, Any]]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") if exc.fp else ""
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = {"error": {"code": "bad_gateway_response", "message": raw[:500]}}
            return exc.code, payload
        except (urllib.error.URLError, OSError) as exc:
            raise CenterUnreachable(str(getattr(exc, "reason", exc))) from exc


# --------------------------------------------------------------------- app
class TerminalApp:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.store = TerminalStore(args.db)
        cfg = self.store.config()
        self.center_url = args.center or cfg.get("center_url") or os.environ.get("CENTER_URL")
        self.terminal_id = (args.terminal_id or cfg.get("terminal_id")
                            or os.environ.get("TERMINAL_ID"))
        self.gate_id = args.gate_id or cfg.get("gate_id") or os.environ.get("GATE_ID")

    def client(self) -> CenterClient:
        return CenterClient(self.center_url or "")

    def require_terminal_id(self) -> str:
        if not self.terminal_id:
            raise TerminalError("terminal_id_missing",
                                "缺少终端编号：init 时传入 --terminal-id 或使用 --terminal-id/环境变量 TERMINAL_ID",
                                exit_code=2)
        return self.terminal_id

    # commands
    def cmd_init(self) -> dict[str, Any]:
        if not self.terminal_id:
            raise TerminalError("terminal_id_missing", "init 必须提供 --terminal-id", exit_code=2)
        self.store.set_meta("terminal_id", self.terminal_id)
        if self.gate_id:
            self.store.set_meta("gate_id", self.gate_id)
        if self.center_url:
            self.store.set_meta("center_url", self.center_url)
        return {"ok": True, "db": self.store.path, "terminal_id": self.terminal_id,
                "gate_id": self.gate_id, "center_url": self.center_url}

    def cmd_pull(self) -> dict[str, Any]:
        tid = self.require_terminal_id()
        status, payload = self.client().request("GET", f"/api/tour/terminals/{tid}/authorizations")
        if status != 200:
            raise self._center_error(status, payload)
        ids = []
        for bundle in payload.get("authorizations", []):
            self.store.upsert_auth_bundle(bundle)
            ids.append(bundle["auth_id"])
        return {"ok": True, "pulled": len(ids), "auth_ids": ids,
                "terminal_id": tid, "server_time": payload.get("server_time")}

    def cmd_checkin(self) -> dict[str, Any]:
        return self.store.checkin(
            auth_id=getattr(self.args, "auth_id", None),
            booking_id=getattr(self.args, "booking_id", None),
            session_id=getattr(self.args, "session_id", None),
            regular=getattr(self.args, "regular", 0) or 0,
            wheelchair=getattr(self.args, "wheelchair", 0) or 0,
            request_id=getattr(self.args, "request_id", None),
            occurred_at=getattr(self.args, "at", None),
        )

    def cmd_status(self) -> dict[str, Any]:
        return self.store.dashboard()

    def cmd_list_auths(self) -> dict[str, Any]:
        return {"ok": True, "auths": self.store.list_auths(getattr(self.args, "auth_id", None))}

    def cmd_records(self) -> dict[str, Any]:
        return {"ok": True, "records": self.store.list_records(
            getattr(self.args, "auth_id", None), pending_only=getattr(self.args, "pending", False))}

    def cmd_seal(self) -> dict[str, Any]:
        if getattr(self.args, "all", False):
            manifests = self.store.seal_all()
            return {"ok": True, "sealed": len(manifests), "seals": manifests}
        auth_id = self._require_auth_arg()
        return {"ok": True, "seal": self.store.seal_auth(auth_id)}

    def cmd_manifest(self) -> dict[str, Any]:
        return {"ok": True, "seal": self.store.get_manifest(self._require_auth_arg())}

    def cmd_push_records(self) -> dict[str, Any]:
        tid = self.require_terminal_id()
        batch_size = max(1, int(getattr(self.args, "batch_size", 50)))
        max_batches = getattr(self.args, "max_batches", None)
        batches = self.store.record_batches(
            getattr(self.args, "auth_id", None), batch_size,
            include_all=bool(getattr(self.args, "all", False)))
        if max_batches is not None:
            batches = batches[:max(0, int(max_batches))]
        client = self.client()
        reports = []
        total_sent = 0
        for batch in batches:
            payload = {"terminal_id": tid, "records": batch}
            status, resp = client.request(
                "POST", f"/api/tour/terminals/{tid}/records", payload)
            if status != 200:
                raise self._center_error(status, resp, stage="upload_records")
            for result in resp.get("results", []):
                self.store.mark_synced([result["release_id"]], result.get("status", "accepted"))
            total_sent += len(batch)
            reports.append({"sent": len(batch), "accepted": resp.get("accepted"),
                            "duplicates": resp.get("duplicates"),
                            "settlements": resp.get("settlements", [])})
        return {"ok": True, "batches": len(reports), "records_sent": total_sent, "reports": reports}

    def cmd_push_seal(self) -> dict[str, Any]:
        tid = self.require_terminal_id()
        auth_id = self._require_auth_arg()
        manifest = self.store.get_manifest(auth_id)
        status, resp = self.client().request(
            "POST", f"/api/tour/terminals/{tid}/seals", manifest)
        if status != 200:
            raise self._center_error(status, resp, stage="upload_seal")
        self.store.mark_seal_uploaded(auth_id)
        return {"ok": True, "response": resp}

    def cmd_sync(self) -> dict[str, Any]:
        tid = self.require_terminal_id()
        report: dict[str, Any] = {"ok": True, "terminal_id": tid, "stages": {}}
        # 1. upload record batches (records may arrive before/after seals)
        try:
            batches = self.store.record_batches(None, max(1, int(self.args.batch_size)), False)
            max_batches = getattr(self.args, "max_batches", None)
            if max_batches is not None:
                batches = batches[:max(0, int(max_batches))]
            client = self.client()
            sent = 0
            for batch in batches:
                status, resp = client.request(
                    "POST", f"/api/tour/terminals/{tid}/records",
                    {"terminal_id": tid, "records": batch})
                if status != 200:
                    raise self._center_error(status, resp, stage="upload_records")
                for result in resp.get("results", []):
                    self.store.mark_synced([result["release_id"]], result.get("status", "accepted"))
                sent += len(batch)
            report["stages"]["records"] = {"batches": len(batches), "records_sent": sent}
        except CenterUnreachable as exc:
            report["ok"] = False
            report["stages"]["records"] = {"error": "center_unreachable", "detail": str(exc)}
            return report
        except TerminalError as exc:
            report["ok"] = False
            report["stages"]["records"] = {"error": exc.code, "detail": exc.message,
                                            "details": exc.details}
            return report

        # 2. upload pending seal manifests
        seal_reports = []
        for manifest in self.store.pending_seals():
            try:
                status, resp = self.client().request(
                    "POST", f"/api/tour/terminals/{tid}/seals", manifest)
                if status != 200:
                    raise self._center_error(status, resp, stage="upload_seal")
                self.store.mark_seal_uploaded(manifest["auth_id"])
                seal_reports.append({"auth_id": manifest["auth_id"], "settlement": resp.get("settlement")})
            except CenterUnreachable as exc:
                report["ok"] = False
                seal_reports.append({"auth_id": manifest["auth_id"],
                                     "error": "center_unreachable", "detail": str(exc)})
                break
            except TerminalError as exc:
                report["ok"] = False
                seal_reports.append({"auth_id": manifest["auth_id"], "error": exc.code,
                                     "detail": exc.message})
        report["stages"]["seals"] = seal_reports

        # 3. refresh authorization statuses from the center
        try:
            status, payload = self.client().request(
                "GET", f"/api/tour/terminals/{tid}/authorizations")
            if status == 200:
                for bundle in payload.get("authorizations", []):
                    self.store.upsert_auth_bundle(bundle)
                report["stages"]["pull"] = {"pulled": payload.get("count", 0)}
            else:
                report["stages"]["pull"] = {"error": payload.get("error", {})}
        except CenterUnreachable as exc:
            report["stages"]["pull"] = {"error": "center_unreachable", "detail": str(exc)}
        report["dashboard"] = self.store.dashboard()
        return report

    def cmd_serve(self) -> dict[str, Any]:
        host = getattr(self.args, "host", "127.0.0.1")
        port = int(getattr(self.args, "port", 8101))
        app = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "GateTerminal/1.0"
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                print(f"[gate-term] {self.address_string()} - {fmt % args}")

            def _send(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if not length:
                    return {}
                raw = self.rfile.read(length)
                value = json.loads(raw.decode("utf-8"))
                return value if isinstance(value, dict) else {}

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path == "/healthz":
                    self._send(200, {"ok": True, "terminal_id": app.terminal_id, "db": app.store.path})
                elif path == "/status":
                    self._send(200, app.store.dashboard())
                elif path == "/auths":
                    self._send(200, {"ok": True, "auths": app.store.list_auths()})
                else:
                    self._send(404, {"error": {"code": "not_found", "message": path}})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0].rstrip("/")
                try:
                    body = self._body()
                    if path == "/checkin":
                        result = app.store.checkin(
                            auth_id=body.get("auth_id"), booking_id=body.get("booking_id"),
                            session_id=body.get("session_id"),
                            regular=int(body.get("regular_count", body.get("regular", 0)) or 0),
                            wheelchair=int(body.get("wheelchair_count", body.get("wheelchair", 0)) or 0),
                            request_id=body.get("request_id"), occurred_at=body.get("occurred_at"))
                        self._send(200, result)
                    elif path == "/seal":
                        if body.get("all"):
                            self._send(200, {"ok": True, "seals": app.store.seal_all()})
                        else:
                            self._send(200, {"ok": True,
                                            "seal": app.store.seal_auth(str(body["auth_id"]))})
                    elif path == "/sync":
                        class _SyncArgs:
                            batch_size = body.get("batch_size", 50)
                            max_batches = body.get("max_batches")
                        old = app.args
                        app.args = _SyncArgs()  # type: ignore[assignment]
                        try:
                            self._send(200, app.cmd_sync())
                        finally:
                            app.args = old
                    else:
                        self._send(404, {"error": {"code": "not_found", "message": path}})
                except TerminalError as exc:
                    self._send(exc.http_status, {"ok": False, "error": {
                        "code": exc.code, "message": exc.message, "details": exc.details}})
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    self._send(400, {"ok": False, "error": {"code": "bad_request", "message": str(exc)}})

        server = ThreadingHTTPServer((host, port), Handler)
        app._http_server = server  # type: ignore[attr-defined]
        print(f"Gate terminal listening on http://{host}:{server.server_address[1]} (db={self.store.path})")
        print("Endpoints: GET /healthz, GET /status, GET /auths, POST /checkin, POST /seal, POST /sync")
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            server.server_close()
            self.store.close()
        return {"ok": True, "served": True}

    def _require_auth_arg(self) -> str:
        auth_id = getattr(self.args, "auth_id", None)
        if not auth_id:
            raise TerminalError("missing_auth_id", "该命令必须提供 --auth-id", exit_code=2)
        return str(auth_id)

    @staticmethod
    def _center_error(status: int, payload: dict[str, Any], stage: str = "request") -> TerminalError:
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            code = error.get("code") or f"center_http_{status}"
            message = error.get("message") or "中心拒绝了请求"
            details = error.get("details") or {}
        else:
            code, message, details = f"center_http_{status}", f"中心返回 {status}", {"payload": payload}
        exit_code = 3 if 400 <= status < 500 else 1
        return TerminalError(code, f"[{stage}] {message}", exit_code=exit_code,
                             details=details, http_status=status if status >= 400 else 502)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=os.environ.get("GATE_TERMINAL_DB", "gate_terminal.db"),
                        help="终端本地 SQLite 路径（默认 gate_terminal.db / $GATE_TERMINAL_DB）")
    common.add_argument("--center", default=os.environ.get("CENTER_URL"),
                        help="中心 HTTP 地址（默认读取本地 init 配置 / $CENTER_URL）")
    common.add_argument("--terminal-id", default=os.environ.get("TERMINAL_ID"),
                        help="本终端编号（默认读取本地 init 配置 / $TERMINAL_ID）")
    common.add_argument("--gate-id", default=os.environ.get("GATE_ID"),
                        help="本闸口编号（默认读取本地 init 配置 / $GATE_ID）")

    parser = argparse.ArgumentParser(
        prog="python3 -m audioguide.gate_terminal",
        description="可断网运行的馆方闸口验票终端（本地持久化 + 联网补传）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[common], help="初始化终端本地库并保存身份/中心地址")
    p_init.set_defaults(func="cmd_init")

    p_pull = sub.add_parser("pull", parents=[common], help="联网拉取分配给本终端的授权")
    p_pull.set_defaults(func="cmd_pull")

    p_ci = sub.add_parser("checkin", parents=[common], help="按报名号登记一次放行（本地先持久化）")
    p_ci.add_argument("--auth-id")
    p_ci.add_argument("--booking-id")
    p_ci.add_argument("--session-id")
    p_ci.add_argument("--regular", type=int, default=0, help="本次放行普通席人数")
    p_ci.add_argument("--wheelchair", type=int, default=0, help="本次放行轮椅位人数")
    p_ci.add_argument("--request-id", help="放行请求幂等号；重送同一号返回原记录")
    p_ci.add_argument("--at", help="放行发生时间 ISO-8601（默认当前 UTC）")
    p_ci.set_defaults(func="cmd_checkin")

    p_status = sub.add_parser("status", parents=[common], help="本地台账与待上传数量（离线可用）")
    p_status.set_defaults(func="cmd_status")

    p_auths = sub.add_parser("auths", parents=[common], help="列出本地授权及余量")
    p_auths.add_argument("--auth-id")
    p_auths.set_defaults(func="cmd_list_auths")

    p_records = sub.add_parser("records", parents=[common], help="列出本地放行记录")
    p_records.add_argument("--auth-id")
    p_records.add_argument("--pending", action="store_true", help="只看未上传记录")
    p_records.set_defaults(func="cmd_records")

    p_seal = sub.add_parser("seal", parents=[common], help="退班封存授权下的全部记录并停用授权")
    p_seal.add_argument("--auth-id")
    p_seal.add_argument("--all", action="store_true", help="封存本终端所有未封存授权（整闸交班）")
    p_seal.set_defaults(func="cmd_seal")

    p_manifest = sub.add_parser("manifest", parents=[common], help="输出封存清单 JSON")
    p_manifest.add_argument("--auth-id", required=True)
    p_manifest.set_defaults(func="cmd_manifest")

    p_pr = sub.add_parser("push-records", parents=[common], help="分批上传本地放行记录")
    p_pr.add_argument("--auth-id")
    p_pr.add_argument("--batch-size", type=int, default=50)
    p_pr.add_argument("--max-batches", type=int, default=None)
    p_pr.add_argument("--all", action="store_true", help="重传已上传记录（用于验证中心幂等/冲突识别）")
    p_pr.set_defaults(func="cmd_push_records")

    p_ps = sub.add_parser("push-seal", parents=[common], help="上传退班封存确认")
    p_ps.add_argument("--auth-id", required=True)
    p_ps.set_defaults(func="cmd_push_seal")

    p_sync = sub.add_parser("sync", parents=[common], help="补传记录与封存、再拉取授权状态")
    p_sync.add_argument("--batch-size", type=int, default=50)
    p_sync.add_argument("--max-batches", type=int, default=None)
    p_sync.set_defaults(func="cmd_sync")

    p_serve = sub.add_parser("serve", parents=[common], help="启动终端本地 HTTP 入口（断网可办 checkin/seal）")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8101)
    p_serve.set_defaults(func="cmd_serve")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    app = TerminalApp(args)
    try:
        result = getattr(app, args.func)()
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        if args.func == "cmd_sync" and isinstance(result, dict) and result.get("ok") is False:
            return 1
        return 0
    except TerminalError as exc:
        print(json.dumps({"ok": False, "error": {
            "code": exc.code, "message": exc.message, "details": exc.details}},
            ensure_ascii=False, indent=2), flush=True)
        return exc.exit_code
    except CenterUnreachable as exc:
        print(json.dumps({"ok": False, "error": {
            "code": "center_unreachable",
            "message": f"无法连接中心: {exc}；本地记录已持久化，联网后执行 sync 补传"}},
            ensure_ascii=False, indent=2), flush=True)
        return 1
    finally:
        if args.func != "cmd_serve":
            app.store.close()


if __name__ == "__main__":
    raise SystemExit(main())
