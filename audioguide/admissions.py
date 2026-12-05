"""Center side of the offline gate ticket-verification subsystem.

The service sits on the same SQLite database and the same shared operation
lock as :class:`~audioguide.booking.BookingService`, so authorization
issuance, record upload, settlement, cancellation and swap decisions are
serialised together.

Accounting identity per (booking, session), for each seat type independently
--------------------------------------------------------------------------------
``ticket`` is the group's booked count for the station (the booking's
``regular_count`` / ``wheelchair_count``; the same count is occupied at every
stop of the route).

* ``confirmed``  (C): release records already held by the center.
* ``encumbered`` (E):
  - settled authorizations contribute their **actual** released totals;
  - every not-yet-settled authorization contributes its full granted quota,
    because before close-out the old gate may still have consumed (or may
    still consume) any part of that slice -- records missing in transit, a
    seal that never arrived or a gate long offline all keep the slice occupied.
* ``offline_pending`` (O) = E - C: the part of the encumbrance not yet
  evidenced by a center-held record ("离线仍可能占用").
* ``allocatable`` (A) = ticket - E: the surplus that may be handed to another
  gate.

Hence ``C + O + A == ticket``.  Issuing a new quota slice ``q`` is allowed
only when ``E + q <= ticket``; after settlement the contribution of a slice
shrinks from its quota to its actual arrivals, freeing the unused surplus.

Admission data is never deleted by cancellation or swap: those use cases only
refuse to remove a station that still has an unsettled authorization or any
release record, and the verification ledger is keyed by ``(booking_id,
session_id)`` so a retained station's ledger keeps working across a swap.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from typing import Any, Callable

from .domain import ApiError, new_id, now_iso, parse_time
from .storage import Database, dumps, loads

# ---------------------------------------------------------------- constants
AUTH_ACTIVE = "active"
AUTH_SEALED = "sealed"
AUTH_SETTLED = "settled"

AUTH_STATUSES = (AUTH_ACTIVE, AUTH_SEALED, AUTH_SETTLED)


def canonical_hash(value: Any) -> str:
    """Stable SHA-256 over the canonical JSON representation of a payload."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_content_hash(item: dict[str, Any]) -> str:
    return canonical_hash({
        "release_id": item["release_id"],
        "auth_id": item["auth_id"],
        "booking_id": item["booking_id"],
        "session_id": item["session_id"],
        "gate_id": item["gate_id"],
        "terminal_id": item["terminal_id"],
        "request_id": item.get("request_id"),
        "regular_count": int(item["regular_count"]),
        "wheelchair_count": int(item["wheelchair_count"]),
        "occurred_at": item.get("occurred_at"),
        "created_at": item.get("created_at"),
    })


def _require_nonneg_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "invalid_count", f"{field} 必须是非负整数") from exc
    if value < 0:
        raise ApiError(400, "invalid_count", f"{field} 不能为负数")
    return value


def _require_text(value: Any, field: str) -> str:
    if value is None or not str(value).strip():
        raise ApiError(400, "missing_field", f"缺少必填字段 {field}")
    return str(value).strip()


class AdmissionService:
    def __init__(self, db: Database, op_lock: threading.RLock | None = None) -> None:
        self.db = db
        self.op_lock = op_lock or threading.RLock()

    # ------------------------------------------------------------- db helpers
    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.db.conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        cur = self.db.conn.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def _txn(self, fn: Callable[[], Any]) -> Any:
        with self.db.lock:
            nested = bool(self.db.conn.in_transaction)
            if nested:
                point = f"sp_adm_{id(fn)}_{threading.get_ident()}"
                self.db.conn.execute(f"SAVEPOINT {point}")
                try:
                    result = fn()
                    self.db.conn.execute(f"RELEASE SAVEPOINT {point}")
                    return result
                except Exception:
                    self.db.conn.execute(f"ROLLBACK TO SAVEPOINT {point}")
                    self.db.conn.execute(f"RELEASE SAVEPOINT {point}")
                    raise
            self.db.conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn()
                self.db.conn.commit()
                return result
            except Exception:
                self.db.conn.rollback()
                raise

    # ------------------------------------------------------------- registry
    def touch_terminal(self, terminal_id: str) -> None:
        if not terminal_id:
            return
        self.db.conn.execute(
            "INSERT INTO tour_terminals(terminal_id,last_seen_at,created_at) "
            "VALUES(?,?,?) ON CONFLICT(terminal_id) DO UPDATE SET last_seen_at=excluded.last_seen_at",
            (terminal_id, now_iso(), now_iso()),
        )

    def register_gate(self, body: dict[str, Any]) -> dict[str, Any]:
        gate_id = _require_text(body.get("gate_id"), "gate_id")
        terminal_id = str(body.get("terminal_id") or "").strip() or None
        name = body.get("name") or body.get("gate_name")
        timestamp = now_iso()
        existing = self._one("SELECT * FROM tour_gates WHERE gate_id=?", (gate_id,))

        def _write() -> None:
            if existing is None:
                self.db.conn.execute(
                    "INSERT INTO tour_gates(gate_id,name,terminal_id,created_at,updated_at) "
                    "VALUES(?,?,?,?,?)",
                    (gate_id, name, terminal_id, timestamp, timestamp),
                )
            else:
                if existing.get("terminal_id") and terminal_id and existing["terminal_id"] != terminal_id:
                    raise ApiError(
                        409, "gate_terminal_mismatch",
                        f"闸口 {gate_id} 已指定终端 {existing['terminal_id']}，不能改绑 {terminal_id}",
                        {"gate_id": gate_id, "existing_terminal_id": existing["terminal_id"],
                         "requested_terminal_id": terminal_id},
                    )
                self.db.conn.execute(
                    "UPDATE tour_gates SET name=COALESCE(?,name), terminal_id=COALESCE(?,terminal_id), "
                    "updated_at=? WHERE gate_id=?",
                    (name, terminal_id, timestamp, gate_id),
                )
            if terminal_id:
                self.touch_terminal(terminal_id)

        self._txn(_write)
        return self.get_gate(gate_id)

    def get_gate(self, gate_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM tour_gates WHERE gate_id=?", (gate_id,))
        if row is None:
            raise ApiError(404, "gate_not_found", f"闸口不存在: {gate_id}")
        term = self._one("SELECT last_seen_at FROM tour_terminals WHERE terminal_id=?",
                         (row.get("terminal_id"),)) if row.get("terminal_id") else None
        row["terminal_last_seen_at"] = term["last_seen_at"] if term else None
        return row

    def list_gates(self) -> dict[str, Any]:
        rows = self._all("SELECT * FROM tour_gates ORDER BY gate_id")
        for row in rows:
            term = self._one("SELECT last_seen_at FROM tour_terminals WHERE terminal_id=?",
                              (row.get("terminal_id"),)) if row.get("terminal_id") else None
            row["terminal_last_seen_at"] = term["last_seen_at"] if term else None
        return {"gates": rows, "count": len(rows)}

    # ------------------------------------------------------------- route views
    def _require_active_booking(self, booking_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM tour_bookings WHERE booking_id=?", (booking_id,))
        if row is None:
            raise ApiError(404, "booking_not_found", f"报名不存在: {booking_id}")
        return row

    def _effective_route_ids(self, booking_id: str) -> list[str]:
        rows = self._all(
            "SELECT session_id FROM tour_booking_stops WHERE booking_id=? ORDER BY position",
            (booking_id,),
        )
        return [r["session_id"] for r in rows]

    def _pending_swap(self, booking_id: str) -> dict[str, Any] | None:
        """The booking's unique pending plan group (the booking can belong to
        at most one pending plan by the booking service's invariant)."""
        return self._one(
            """
            SELECT p.plan_id, p.status AS plan_status,
                   g.original_route_json, g.selected_route_json
            FROM tour_swap_plan_groups g
            JOIN tour_swap_plans p ON p.plan_id = g.plan_id
            WHERE g.booking_id=? AND p.status=?
            """,
            (booking_id, "pending"),
        )

    # ------------------------------------------------------------- accounting
    def _record_totals(self, auth_id: str) -> dict[str, int]:
        row = self._one(
            "SELECT COALESCE(SUM(regular_count),0) AS regular, "
            "COALESCE(SUM(wheelchair_count),0) AS wheelchair, COUNT(*) AS n "
            "FROM tour_admission_records WHERE auth_id=?",
            (auth_id,),
        )
        assert row is not None
        return {"regular": int(row["regular"]), "wheelchair": int(row["wheelchair"]), "count": int(row["n"])}

    def _auth_rows_for(self, booking_id: str, session_id: str) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM tour_admission_auths WHERE booking_id=? AND session_id=? ORDER BY created_at, auth_id",
            (booking_id, session_id),
        )

    def encumbrance(self, booking_id: str, session_id: str) -> dict[str, int]:
        """Conservative occupied quota E for one group-station."""
        enc = {"regular": 0, "wheelchair": 0}
        for auth in self._auth_rows_for(booking_id, session_id):
            totals = self._record_totals(auth["auth_id"])
            if auth["status"] == AUTH_SETTLED:
                enc["regular"] += totals["regular"]
                enc["wheelchair"] += totals["wheelchair"]
            else:
                # Unsettled slice: the whole granted quota stays occupied.
                enc["regular"] += int(auth["regular_quota"])
                enc["wheelchair"] += int(auth["wheelchair_quota"])
        return enc

    def confirmed_totals(self, booking_id: str, session_id: str) -> dict[str, int]:
        row = self._one(
            "SELECT COALESCE(SUM(regular_count),0) AS regular, "
            "COALESCE(SUM(wheelchair_count),0) AS wheelchair, COUNT(*) AS n "
            "FROM tour_admission_records WHERE booking_id=? AND session_id=?",
            (booking_id, session_id),
        )
        assert row is not None
        return {"regular": int(row["regular"]), "wheelchair": int(row["wheelchair"]), "count": int(row["n"])}

    def locked_session_ids(self, booking_id: str) -> set[str]:
        """Stations that cannot be removed from the effective route: a station
        with any unsettled authorization or any received release record."""
        locked: set[str] = set()
        for row in self._all(
            "SELECT DISTINCT session_id FROM tour_admission_auths "
            "WHERE booking_id=? AND status<>?",
            (booking_id, AUTH_SETTLED),
        ):
            locked.add(row["session_id"])
        for row in self._all(
            "SELECT DISTINCT session_id FROM tour_admission_records WHERE booking_id=?",
            (booking_id,),
        ):
            locked.add(row["session_id"])
        return locked

    def lock_details(self, booking_id: str, session_ids: list[str]) -> list[dict[str, Any]]:
        locked = self.locked_session_ids(booking_id)
        details = []
        for session_id in session_ids:
            if session_id not in locked:
                continue
            auths = self._all(
                "SELECT auth_id, gate_id, terminal_id, status, regular_quota, wheelchair_quota "
                "FROM tour_admission_auths WHERE booking_id=? AND session_id=? ORDER BY auth_id",
                (booking_id, session_id),
            )
            record_count = self._one(
                "SELECT COUNT(*) AS n FROM tour_admission_records WHERE booking_id=? AND session_id=?",
                (booking_id, session_id),
            )
            details.append({
                "session_id": session_id,
                "unsettled_auth_ids": [a["auth_id"] for a in auths if a["status"] != AUTH_SETTLED],
                "auth_ids": [a["auth_id"] for a in auths],
                "record_count": int(record_count["n"]) if record_count else 0,
            })
        return details

    def assert_stations_removable(self, booking_id: str, session_ids: list[str]) -> None:
        blocked = self.lock_details(booking_id, session_ids)
        if blocked:
            raise ApiError(
                409,
                "admission_station_locked",
                "该团相关站仍有未结清授权或已有放行记录，不能通过退订或换场把该站移出生效线路",
                {"booking_id": booking_id, "blocked_stations": blocked},
            )

    def assert_route_preserves_locks(self, booking_id: str, route: list[str]) -> None:
        """Defensive check at swap apply: every station currently carrying
        live admission state must still be in the selected line."""
        route_set = set(route)
        dropped = sorted(sid for sid in self.locked_session_ids(booking_id) if sid not in route_set)
        if dropped:
            raise ApiError(
                409,
                "admission_station_locked",
                "选中线路将移除仍有未结清授权或放行记录的站，整批换票中止，原票照常",
                {"booking_id": booking_id, "dropped_locked_stations": dropped, "route": route},
            )

    # ------------------------------------------------------------- authorizations
    def issue_authorization(self, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        booking_id = _require_text(body.get("booking_id"), "booking_id")
        session_id = _require_text(body.get("session_id"), "session_id")
        gate_id = _require_text(body.get("gate_id"), "gate_id")
        terminal_id = _require_text(body.get("terminal_id"), "terminal_id")
        regular_quota = _require_nonneg_int(
            body.get("regular_quota", body.get("regular")), "regular_quota")
        wheelchair_quota = _require_nonneg_int(
            body.get("wheelchair_quota", body.get("wheelchair")), "wheelchair_quota")
        if regular_quota + wheelchair_quota <= 0:
            raise ApiError(400, "invalid_quota", "普通席与轮椅位分配数不能全为 0")

        request_content = {
            "booking_id": booking_id,
            "session_id": session_id,
            "gate_id": gate_id,
            "terminal_id": terminal_id,
            "regular_quota": regular_quota,
            "wheelchair_quota": wheelchair_quota,
        }
        request_hash = canonical_hash(request_content)
        raw_idem = body.get("idempotency_key")
        idem = str(raw_idem).strip() if raw_idem not in (None, "") else None

        # Idempotency first: a re-sent issuance request always returns the
        # original authorization (or rejects a changed-content replay), even
        # if route state has moved on since the first request.
        if idem:
            existing_idem = self._one(
                "SELECT * FROM tour_admission_auths WHERE idempotency_key=?", (idem,)
            )
            if existing_idem is not None:
                if existing_idem["request_hash"] != request_hash:
                    raise ApiError(
                        409,
                        "idempotency_conflict",
                        "同一发权请求号重送但内容已改变，已拒绝；请使用新的请求号办理新分配",
                        {"idempotency_key": idem, "existing_auth_id": existing_idem["auth_id"]},
                    )
                return self.get_authorization(existing_idem["auth_id"]), False

        booking = self._require_active_booking(booking_id)
        if booking["status"] != "active":
            raise ApiError(409, "booking_not_active", f"团体报名不是有效状态: {booking_id}")
        session = self._one("SELECT * FROM tour_sessions WHERE session_id=?", (session_id,))
        if session is None:
            raise ApiError(404, "tour_session_not_found", f"讲解场次不存在: {session_id}")

        # While a joint swap is pending, new slices may only target stations
        # present in both the original and the selected line.  This gate takes
        # precedence over the current-route check so that a selected-only new
        # station reports the specific "wait until the swap takes effect" rule.
        pending = self._pending_swap(booking_id)
        intersection: list[str] | None = None
        if pending is not None:
            original = loads(pending["original_route_json"], [])
            selected = loads(pending["selected_route_json"], [])
            intersection = [sid for sid in original if sid in set(selected)]
            if session_id not in intersection:
                raise ApiError(
                    409,
                    "station_not_in_swap_intersection",
                    "换场方案待确认期间，只能为原线路与选中线路共同包含的站发新授权；尚未生效的新站等换票后再办",
                    {"plan_id": pending["plan_id"], "original_route": original,
                     "selected_route": selected, "intersection": intersection,
                     "session_id": session_id},
                )
        else:
            route_ids = self._effective_route_ids(booking_id)
            if session_id not in route_ids:
                raise ApiError(
                    409,
                    "station_not_on_effective_route",
                    "只能为该团当前生效线路中的站分配验票名额",
                    {"booking_id": booking_id, "session_id": session_id, "effective_route": route_ids},
                )

        # Quota guard: existing encumbrance (settled actuals + full unsettled
        # slices) plus the new slice must stay inside the group's ticket.
        ticket_r = int(booking["regular_count"])
        ticket_w = int(booking["wheelchair_count"])
        enc = self.encumbrance(booking_id, session_id)
        if enc["regular"] + regular_quota > ticket_r or enc["wheelchair"] + wheelchair_quota > ticket_w:
            raise ApiError(
                409,
                "admission_quota_exceeded",
                "该团该站各闸口已放行与仍可能离线放行的名额合计超出票额，不能再分配",
                {
                    "booking_id": booking_id,
                    "session_id": session_id,
                    "ticket_regular": ticket_r,
                    "ticket_wheelchair": ticket_w,
                    "encumbered_regular": enc["regular"],
                    "encumbered_wheelchair": enc["wheelchair"],
                    "requested_regular": regular_quota,
                    "requested_wheelchair": wheelchair_quota,
                    "allocatable_regular": ticket_r - enc["regular"],
                    "allocatable_wheelchair": ticket_w - enc["wheelchair"],
                    "intersection": intersection,
                },
            )

        auth_id = body.get("auth_id") or new_id("auth")
        if self._one("SELECT auth_id FROM tour_admission_auths WHERE auth_id=?", (auth_id,)):
            raise ApiError(409, "authorization_exists", f"授权 ID 已存在: {auth_id}")
        timestamp = now_iso()

        def _write() -> None:
            self.db.conn.execute(
                "INSERT INTO tour_admission_auths(auth_id,booking_id,session_id,gate_id,terminal_id,"
                "regular_quota,wheelchair_quota,status,idempotency_key,request_hash,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (auth_id, booking_id, session_id, gate_id, terminal_id,
                 regular_quota, wheelchair_quota, AUTH_ACTIVE, idem, request_hash, timestamp),
            )
            # Auto-register the gate/terminal binding (consistent with the
            # designated terminal named in the authorization).
            self.db.conn.execute(
                "INSERT INTO tour_gates(gate_id,name,terminal_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(gate_id) DO UPDATE SET "
                "terminal_id=COALESCE(excluded.terminal_id, tour_gates.terminal_id), updated_at=excluded.updated_at",
                (gate_id, body.get("gate_name") or body.get("name"), terminal_id, timestamp, timestamp),
            )
            self.touch_terminal(terminal_id)

        try:
            self._txn(_write)
        except sqlite3.IntegrityError as exc:
            # Backstop for a same-key race across processes (the HTTP lock
            # serialises requests inside one server): collapse to the recorded
            # idempotent outcome or a conflict/duplicate-id error.
            if idem:
                winner = self._one(
                    "SELECT * FROM tour_admission_auths WHERE idempotency_key=?", (idem,)
                )
                if winner is not None:
                    if winner["request_hash"] != request_hash:
                        raise ApiError(
                            409, "idempotency_conflict",
                            "同一发权请求号重送但内容已改变，已拒绝",
                            {"idempotency_key": idem, "existing_auth_id": winner["auth_id"]},
                        ) from exc
                    return self.get_authorization(winner["auth_id"]), False
            raise ApiError(409, "authorization_exists",
                           f"授权 ID 或请求号冲突: {auth_id}") from exc
        return self.get_authorization(auth_id), True

    def _seal_public(self, seal: dict[str, Any]) -> dict[str, Any]:
        ids = loads(seal["release_ids_json"], []) or []
        return {
            "seal_id": seal["seal_id"],
            "auth_id": seal["auth_id"],
            "terminal_id": seal["terminal_id"],
            "gate_id": seal["gate_id"],
            "sealed_at": seal["sealed_at"],
            "release_ids": ids,
            "expected_record_count": len(ids),
            "regular_total": int(seal["regular_total"]),
            "wheelchair_total": int(seal["wheelchair_total"]),
            "received_at": seal["received_at"],
        }

    def _settlement_view(self, auth_row: dict[str, Any]) -> dict[str, Any] | None:
        seal = self._one("SELECT * FROM tour_admission_seals WHERE auth_id=?", (auth_row["auth_id"],))
        if seal is None:
            return None
        ids = loads(seal["release_ids_json"], []) or []
        have_rows = self._all(
            "SELECT release_id FROM tour_admission_records WHERE auth_id=?", (auth_row["auth_id"],)
        )
        have = {r["release_id"] for r in have_rows}
        missing = [rid for rid in ids if rid not in have]
        summary = loads(auth_row.get("settle_summary_json"), None)
        return {
            "seal_id": seal["seal_id"],
            "expected_record_count": len(ids),
            "received_manifest_records": len(ids) - len(missing),
            "missing_release_ids": missing,
            "settled": auth_row["status"] == AUTH_SETTLED,
            "settled_at": auth_row.get("settled_at"),
            "summary": summary,
        }

    def get_authorization(self, auth_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM tour_admission_auths WHERE auth_id=?", (auth_id,))
        if row is None:
            raise ApiError(404, "authorization_not_found", f"验票授权不存在: {auth_id}")
        return self._auth_public(row)

    def _auth_public(self, row: dict[str, Any]) -> dict[str, Any]:
        totals = self._record_totals(row["auth_id"])
        data = dict(row)
        data["released_regular"] = totals["regular"]
        data["released_wheelchair"] = totals["wheelchair"]
        data["record_count"] = totals["count"]
        seal = self._one("SELECT * FROM tour_admission_seals WHERE auth_id=?", (row["auth_id"],))
        data["seal"] = self._seal_public(seal) if seal else None
        data["settlement"] = self._settlement_view(row)
        term = self._one("SELECT last_seen_at FROM tour_terminals WHERE terminal_id=?",
                         (row["terminal_id"],))
        data["terminal_last_seen_at"] = term["last_seen_at"] if term else None
        return data

    def list_authorizations(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        where: list[str] = []
        params: list[Any] = []
        for key, column in (("booking_id", "booking_id"), ("session_id", "session_id"),
                            ("gate_id", "gate_id"), ("terminal_id", "terminal_id"),
                            ("status", "status"), ("idempotency_key", "idempotency_key")):
            value = query.get(key)
            if value:
                where.append(f"{column}=?")
                params.append(value)
        sql = "SELECT * FROM tour_admission_auths"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, auth_id"
        rows = self._all(sql, tuple(params))
        return {"authorizations": [self._auth_public(r) for r in rows], "count": len(rows)}

    def terminal_authorizations(self, terminal_id: str) -> dict[str, Any]:
        self._txn(lambda: self.touch_terminal(terminal_id))
        rows = self._all(
            "SELECT * FROM tour_admission_auths WHERE terminal_id=? ORDER BY created_at, auth_id",
            (terminal_id,),
        )
        return {
            "terminal_id": terminal_id,
            "authorizations": [self._auth_public(r) for r in rows],
            "count": len(rows),
            "server_time": now_iso(),
        }

    # ------------------------------------------------------------- record ingest
    def _normalize_record(self, raw: dict[str, Any], index: int) -> dict[str, Any]:
        prefix = f"records[{index}]"
        release_id = _require_text(raw.get("release_id"), f"{prefix}.release_id")
        auth_id = _require_text(raw.get("auth_id"), f"{prefix}.auth_id")
        booking_id = _require_text(raw.get("booking_id"), f"{prefix}.booking_id")
        session_id = _require_text(raw.get("session_id"), f"{prefix}.session_id")
        gate_id = _require_text(raw.get("gate_id"), f"{prefix}.gate_id")
        terminal_id = _require_text(raw.get("terminal_id"), f"{prefix}.terminal_id")
        regular = _require_nonneg_int(raw.get("regular_count", raw.get("regular")),
                                      f"{prefix}.regular_count")
        wheelchair = _require_nonneg_int(raw.get("wheelchair_count", raw.get("wheelchair")),
                                         f"{prefix}.wheelchair_count")
        if regular + wheelchair <= 0:
            raise ApiError(400, "invalid_release_counts",
                           f"{prefix}: 一次放行的普通席与轮椅位不能同时为 0")
        request_id = raw.get("request_id") or None
        if request_id is not None:
            request_id = str(request_id)
        occurred_at = raw.get("occurred_at")
        if occurred_at:
            parse_time(occurred_at, f"{prefix}.occurred_at")  # validate only
        created_at = raw.get("created_at") or now_iso()
        return {
            "release_id": release_id,
            "auth_id": auth_id,
            "booking_id": booking_id,
            "session_id": session_id,
            "gate_id": gate_id,
            "terminal_id": terminal_id,
            "request_id": request_id,
            "regular_count": regular,
            "wheelchair_count": wheelchair,
            "occurred_at": occurred_at,
            "created_at": created_at,
            "payload_hash": record_content_hash({
                "release_id": release_id, "auth_id": auth_id, "booking_id": booking_id,
                "session_id": session_id, "gate_id": gate_id, "terminal_id": terminal_id,
                "request_id": request_id, "regular_count": regular,
                "wheelchair_count": wheelchair, "occurred_at": occurred_at,
                "created_at": created_at,
            }),
        }

    def ingest_records(self, terminal_id: str, body: dict[str, Any]) -> dict[str, Any]:
        terminal_id = str(terminal_id)
        raw_records = body.get("records")
        if not isinstance(raw_records, list) or not raw_records:
            raise ApiError(400, "missing_records", "回传体必须包含非空 records 数组")
        if body.get("terminal_id") and str(body["terminal_id"]) != terminal_id:
            raise ApiError(409, "terminal_mismatch", "路径终端与报文终端不一致")
        items = [self._normalize_record(raw, i) for i, raw in enumerate(raw_records)]

        outcomes: list[dict[str, Any]] = []
        affected_auths: set[str] = set()

        def _write() -> None:
            self.touch_terminal(terminal_id)
            for item in items:
                aid = item["auth_id"]
                auth = self._one("SELECT * FROM tour_admission_auths WHERE auth_id=?", (aid,))
                if auth is None:
                    raise ApiError(404, "authorization_not_found",
                                   f"放行记录引用的授权不存在: {aid}", {"release_id": item["release_id"]})
                if auth["terminal_id"] != terminal_id or item["terminal_id"] != terminal_id:
                    raise ApiError(
                        409, "terminal_auth_mismatch",
                        "放行记录不属于路径中的终端或该授权",
                        {"release_id": item["release_id"], "auth_terminal_id": auth["terminal_id"],
                         "path_terminal_id": terminal_id},
                    )
                for field, value in (("booking_id", item["booking_id"]),
                                     ("session_id", item["session_id"]),
                                     ("gate_id", item["gate_id"])):
                    if auth[field] != value:
                        raise ApiError(
                            409, "record_authorization_mismatch",
                            f"放行记录的 {field} 与授权不一致",
                            {"release_id": item["release_id"], "auth_id": aid,
                             "auth_value": auth[field], "record_value": value},
                        )

                existing = self._one(
                    "SELECT * FROM tour_admission_records WHERE release_id=?", (item["release_id"],)
                )
                if existing is not None:
                    if existing["payload_hash"] == item["payload_hash"]:
                        outcomes.append({"release_id": item["release_id"], "auth_id": aid,
                                         "status": "duplicate"})
                        continue
                    raise ApiError(
                        409,
                        "admission_record_conflict",
                        "收到与原放行记录同 release_id 但内容不同的重送；原记录已保留，冲突重送被拒绝",
                        {"release_id": item["release_id"],
                         "existing": self._record_row_public(existing),
                         "incoming": item},
                    )

                if item["request_id"]:
                    same_request = self._one(
                        "SELECT release_id FROM tour_admission_records WHERE auth_id=? AND request_id=?",
                        (aid, item["request_id"]),
                    )
                    if same_request is not None:
                        raise ApiError(
                            409,
                            "admission_request_conflict",
                            "同一放行请求号在该授权下已登记为另一条记录，改过内容的重送被拒绝",
                            {"auth_id": aid, "request_id": item["request_id"],
                             "existing_release_id": same_request["release_id"],
                             "incoming_release_id": item["release_id"]},
                        )

                if auth["status"] == AUTH_SETTLED:
                    raise ApiError(
                        409, "authorization_settled",
                        "授权已办结，封存后不应再产生新的放行记录",
                        {"auth_id": aid, "release_id": item["release_id"]},
                    )

                totals = self._record_totals(aid)
                if (totals["regular"] + item["regular_count"] > int(auth["regular_quota"])
                        or totals["wheelchair"] + item["wheelchair_count"] > int(auth["wheelchair_quota"])):
                    raise ApiError(
                        409,
                        "auth_quota_exceeded",
                        "回传放行累计超过该闸口授权的两类名额之一（两类独立校验），整批回传未写入",
                        {"auth_id": aid, "quota_regular": int(auth["regular_quota"]),
                         "quota_wheelchair": int(auth["wheelchair_quota"]),
                         "known_regular": totals["regular"], "known_wheelchair": totals["wheelchair"],
                         "incoming_regular": item["regular_count"],
                         "incoming_wheelchair": item["wheelchair_count"]},
                    )

                timestamp = now_iso()
                self.db.conn.execute(
                    "INSERT INTO tour_admission_records(release_id,auth_id,booking_id,session_id,gate_id,"
                    "terminal_id,request_id,regular_count,wheelchair_count,occurred_at,client_created_at,"
                    "payload_hash,received_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (item["release_id"], aid, item["booking_id"], item["session_id"], item["gate_id"],
                     item["terminal_id"], item["request_id"], item["regular_count"],
                     item["wheelchair_count"], item.get("occurred_at"), item.get("created_at"),
                     item["payload_hash"], timestamp, timestamp),
                )
                outcomes.append({"release_id": item["release_id"], "auth_id": aid, "status": "accepted"})
                affected_auths.add(aid)

        self._txn(_write)
        settlements = [self._try_settle(aid) for aid in sorted(affected_auths)]
        accepted = sum(1 for o in outcomes if o["status"] == "accepted")
        duplicates = sum(1 for o in outcomes if o["status"] == "duplicate")
        return {
            "ok": True,
            "terminal_id": terminal_id,
            "received": len(items),
            "accepted": accepted,
            "duplicates": duplicates,
            "results": outcomes,
            "settlements": settlements,
            "server_time": now_iso(),
        }

    def _record_row_public(self, row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in (
            "release_id", "auth_id", "booking_id", "session_id", "gate_id", "terminal_id",
            "request_id", "regular_count", "wheelchair_count", "occurred_at",
            "client_created_at", "received_at")}

    # ------------------------------------------------------------- seal ingest
    def ingest_seal(self, terminal_id: str, body: dict[str, Any]) -> dict[str, Any]:
        terminal_id = str(terminal_id)
        auth_id = _require_text(body.get("auth_id"), "auth_id")
        auth = self._one("SELECT * FROM tour_admission_auths WHERE auth_id=?", (auth_id,))
        if auth is None:
            raise ApiError(404, "authorization_not_found", f"验票授权不存在: {auth_id}")
        if auth["terminal_id"] != terminal_id:
            raise ApiError(409, "terminal_auth_mismatch",
                           "退班封存确认不属于路径中的终端", {"auth_id": auth_id})

        release_ids = body.get("release_ids")
        if not isinstance(release_ids, list) or not all(isinstance(x, str) and x.strip() for x in release_ids):
            raise ApiError(400, "invalid_seal_manifest", "release_ids 必须是字符串 ID 列表（可以为空）")
        release_ids = [str(x) for x in release_ids]
        if len(set(release_ids)) != len(release_ids):
            raise ApiError(400, "invalid_seal_manifest", "封存清单中的 release_id 不得重复")
        regular_total = _require_nonneg_int(body.get("regular_total", body.get("regular")),
                                            "regular_total")
        wheelchair_total = _require_nonneg_int(body.get("wheelchair_total", body.get("wheelchair")),
                                               "wheelchair_total")
        sealed_at = body.get("sealed_at") or now_iso()
        parse_time(sealed_at, "sealed_at")
        seal_id = body.get("seal_id") or new_id("seal")
        seal_id = str(seal_id)
        idem = body.get("idempotency_key") or None
        content = {
            "seal_id": seal_id, "auth_id": auth_id, "terminal_id": terminal_id,
            "gate_id": auth["gate_id"], "sealed_at": sealed_at,
            "release_ids": release_ids, "regular_total": regular_total,
            "wheelchair_total": wheelchair_total,
        }
        hash_value = canonical_hash(content)

        existing_by_auth = self._one(
            "SELECT * FROM tour_admission_seals WHERE auth_id=?", (auth_id,))
        if existing_by_auth is not None:
            if existing_by_auth["payload_hash"] != hash_value:
                raise ApiError(
                    409, "seal_conflict",
                    "同一授权的退班封存清单重送内容不一致，已拒绝；原封存记录保留",
                    {"auth_id": auth_id, "existing_seal_id": existing_by_auth["seal_id"]},
                )
            self._txn(lambda: self.touch_terminal(terminal_id))
            settlement = self._try_settle(auth_id)
            return {"ok": True, "replayed": True, "seal": self._seal_public(existing_by_auth),
                    "settlement": settlement}

        existing_by_id = self._one("SELECT * FROM tour_admission_seals WHERE seal_id=?", (seal_id,))
        if existing_by_id is not None and existing_by_id["auth_id"] != auth_id:
            raise ApiError(409, "seal_conflict", "seal_id 已属于另一个授权", {"seal_id": seal_id})

        def _write() -> None:
            self.touch_terminal(terminal_id)
            self.db.conn.execute(
                "INSERT INTO tour_admission_seals(seal_id,auth_id,terminal_id,gate_id,sealed_at,"
                "release_ids_json,regular_total,wheelchair_total,payload_hash,idempotency_key,received_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (seal_id, auth_id, terminal_id, auth["gate_id"], sealed_at,
                 dumps(release_ids), regular_total, wheelchair_total, hash_value, idem, now_iso()),
            )
            # A seal only moves an active authorization to sealed; a settled
            # one stays settled (the duplicate path above handles replays).
            self.db.conn.execute(
                "UPDATE tour_admission_auths SET status=?, sealed_at=COALESCE(sealed_at,?) "
                "WHERE auth_id=? AND status=?",
                (AUTH_SEALED, sealed_at, auth_id, AUTH_ACTIVE),
            )

        self._txn(_write)
        seal_row = self._one("SELECT * FROM tour_admission_seals WHERE seal_id=?", (seal_id,))
        settlement = self._try_settle(auth_id)
        return {"ok": True, "replayed": False, "seal": self._seal_public(seal_row),
                "settlement": settlement}

    def reconcile(self, auth_id: str) -> dict[str, Any]:
        self.get_authorization(auth_id)  # 404 if missing
        return self._try_settle(auth_id)

    def _try_settle(self, auth_id: str) -> dict[str, Any]:
        """Settle once the seal manifest's complete pre-close record set has
        arrived and its totals reconcile."""
        auth = self._one("SELECT * FROM tour_admission_auths WHERE auth_id=?", (auth_id,))
        if auth is None:
            raise ApiError(404, "authorization_not_found", f"验票授权不存在: {auth_id}")
        seal = self._one("SELECT * FROM tour_admission_seals WHERE auth_id=?", (auth_id,))
        if seal is None:
            return {"auth_id": auth_id, "settled": False, "reason": "no_seal",
                    "missing_release_ids": [], "expected_record_count": 0, "received_record_count": 0}
        ids = loads(seal["release_ids_json"], []) or []
        record_rows = self._all(
            "SELECT * FROM tour_admission_records WHERE auth_id=?", (auth_id,))
        by_id = {r["release_id"]: r for r in record_rows}
        missing = [rid for rid in ids if rid not in by_id]
        if missing:
            return {"auth_id": auth_id, "settled": False, "reason": "waiting_records",
                    "missing_release_ids": missing, "expected_record_count": len(ids),
                    "received_record_count": len(ids) - len(missing)}
        sum_r = sum(int(by_id[rid]["regular_count"]) for rid in ids)
        sum_w = sum(int(by_id[rid]["wheelchair_count"]) for rid in ids)
        if sum_r != int(seal["regular_total"]) or sum_w != int(seal["wheelchair_total"]):
            return {"auth_id": auth_id, "settled": False, "reason": "totals_mismatch",
                    "manifest_regular_total": int(seal["regular_total"]),
                    "manifest_wheelchair_total": int(seal["wheelchair_total"]),
                    "record_regular_total": sum_r, "record_wheelchair_total": sum_w,
                    "missing_release_ids": []}

        extra = [r["release_id"] for r in record_rows if r["release_id"] not in set(ids)]
        summary = {
            "confirmed_regular": sum_r,
            "confirmed_wheelchair": sum_w,
            "record_count": len(ids),
            "extra_records_not_in_manifest": extra,
            "seal_id": seal["seal_id"],
        }
        if auth["status"] != AUTH_SETTLED:
            timestamp = now_iso()

            def _write() -> None:
                self.db.conn.execute(
                    "UPDATE tour_admission_auths SET status=?, settled_at=?, settle_summary_json=? "
                    "WHERE auth_id=?",
                    (AUTH_SETTLED, timestamp, dumps(summary), auth_id),
                )

            self._txn(_write)
        return {"auth_id": auth_id, "settled": True, "reason": "settled",
                "settled_at": auth["settled_at"] or now_iso(), "summary": summary,
                "missing_release_ids": []}

    # ------------------------------------------------------------- dashboards
    def session_summary(self, session_id: str) -> dict[str, Any]:
        session = self._one("SELECT * FROM tour_sessions WHERE session_id=?", (session_id,))
        if session is None:
            raise ApiError(404, "tour_session_not_found", f"讲解场次不存在: {session_id}")

        groups: list[dict[str, Any]] = []
        seen: set[str] = set()
        roster = self._all(
            """
            SELECT b.booking_id, b.leader_name, b.contact, b.regular_count, b.wheelchair_count,
                   b.status AS booking_status
            FROM tour_booking_stops s
            JOIN tour_bookings b ON b.booking_id = s.booking_id
            WHERE s.session_id=? AND b.status='active'
            ORDER BY s.position, b.booking_id
            """,
            (session_id,),
        )
        for booking in roster:
            seen.add(booking["booking_id"])
            groups.append(self._group_summary(booking, session_id))

        # Defensive: admission activity can exist for a booking whose stop row
        # was removed only through paths that preserve the ledger (currently
        # blocked while activity exists; keep the view complete anyway).
        extra_pairs = self._all(
            "SELECT DISTINCT booking_id FROM tour_admission_auths WHERE session_id=?", (session_id,))
        for pair in extra_pairs:
            bid = pair["booking_id"]
            if bid in seen:
                continue
            booking = self._one("SELECT * FROM tour_bookings WHERE booking_id=?", (bid,))
            if booking is None:
                booking = {"booking_id": bid, "leader_name": None, "contact": None,
                           "regular_count": 0, "wheelchair_count": 0, "status": "unknown"}
            groups.append(self._group_summary(booking, session_id))

        totals = {
            "ticket_regular": sum(g["ticket_regular"] for g in groups),
            "ticket_wheelchair": sum(g["ticket_wheelchair"] for g in groups),
            "confirmed_regular": sum(g["confirmed_regular"] for g in groups),
            "confirmed_wheelchair": sum(g["confirmed_wheelchair"] for g in groups),
            "offline_pending_regular": sum(g["offline_pending_regular"] for g in groups),
            "offline_pending_wheelchair": sum(g["offline_pending_wheelchair"] for g in groups),
            "allocatable_regular": sum(g["allocatable_regular"] for g in groups),
            "allocatable_wheelchair": sum(g["allocatable_wheelchair"] for g in groups),
        }
        return {"session_id": session_id, "session_title": session["title"],
                "groups": groups, "group_count": len(groups), "totals": totals,
                "server_time": now_iso()}

    def _group_summary(self, booking: dict[str, Any], session_id: str) -> dict[str, Any]:
        bid = booking["booking_id"]
        ticket_r = int(booking["regular_count"])
        ticket_w = int(booking["wheelchair_count"])
        confirmed = self.confirmed_totals(bid, session_id)
        enc = self.encumbrance(bid, session_id)
        offline_r = enc["regular"] - confirmed["regular"]
        offline_w = enc["wheelchair"] - confirmed["wheelchair"]
        alloc_r = ticket_r - enc["regular"]
        alloc_w = ticket_w - enc["wheelchair"]
        auth_rows = self._auth_rows_for(bid, session_id)
        auths = [self._auth_public(r) for r in auth_rows]
        return {
            "booking_id": bid,
            "leader_name": booking.get("leader_name"),
            "contact": booking.get("contact"),
            "booking_status": booking.get("status"),
            "session_id": session_id,
            "ticket_regular": ticket_r,
            "ticket_wheelchair": ticket_w,
            "confirmed_regular": confirmed["regular"],
            "confirmed_wheelchair": confirmed["wheelchair"],
            "confirmed_record_count": confirmed["count"],
            "encumbered_regular": enc["regular"],
            "encumbered_wheelchair": enc["wheelchair"],
            "offline_pending_regular": max(0, offline_r),
            "offline_pending_wheelchair": max(0, offline_w),
            "allocatable_regular": alloc_r,
            "allocatable_wheelchair": alloc_w,
            "auth_count": len(auths),
            "unsettled_auth_count": sum(1 for a in auths if a["status"] != AUTH_SETTLED),
            "auths": auths,
        }

    def booking_ledger(self, booking_id: str) -> dict[str, Any]:
        booking = self._require_active_booking_any_status(booking_id)
        route = self._all(
            """
            SELECT s.position, s.session_id, t.title, t.venue, t.planned_start_at, t.planned_end_at
            FROM tour_booking_stops s JOIN tour_sessions t ON t.session_id=s.session_id
            WHERE s.booking_id=? ORDER BY s.position
            """,
            (booking_id,),
        )
        auth_rows = self._all(
            "SELECT * FROM tour_admission_auths WHERE booking_id=? ORDER BY created_at, auth_id",
            (booking_id,),
        )
        records = self._all(
            "SELECT * FROM tour_admission_records WHERE booking_id=? ORDER BY received_at, release_id",
            (booking_id,),
        )
        return {
            "booking": dict(booking),
            "effective_route": route,
            "authorizations": [self._auth_public(r) for r in auth_rows],
            "records": [self._record_row_public(r) for r in records],
            "record_count": len(records),
            "server_time": now_iso(),
        }

    def _require_active_booking_any_status(self, booking_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM tour_bookings WHERE booking_id=?", (booking_id,))
        if row is None:
            raise ApiError(404, "booking_not_found", f"报名不存在: {booking_id}")
        return row
