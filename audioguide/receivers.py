"""Cross-desk hearing-receiver borrow / return service.

A self-contained sub-service sharing the same SQLite database and the same
global operation lock as the tour booking and offline admission services.

Domain rules implemented here
----------------------------
* Museum staff register each receiver by durable ``serial_no``, the set of
  feature codes it supports and the desk where it physically is now.
* Every reservation binds one valid tour registration (``booking_id``),
  requires a feature set that ONE device must satisfy wholesale, and fixes
  a pickup desk, a (possibly different) return desk and an agreed borrow
  window.  These windows are staff-registered and never touched by joint
  venue swaps.
* Arrangement is a time-expanded chain assignment.  A device can serve a
  sequence of reservations: after reservation ``r`` it is predicted to be at
  ``r.return_desk_id`` at ``r.end_at``, ready for the next reservation whose
  pickup desk is that desk and whose effective start is not before then.
  Reservations whose start has passed but which are still uncollected are
  judged from the current moment (effective start = now) and need a device
  physically at their pickup desk right now.  A lent device past its agreed
  end without a return is excluded from planning (location unknown).
* The board classification is the lexicographically priority-maximal
  feasible coverage: reservations are processed by first-registration order
  (``priority_seq``); reservation k is ``arrangeable`` iff the prefix of all
  kept earlier reservations plus k has a feasible chain assignment.  Every
  read re-derives the result from current facts, so arrivals, loans,
  returns, cancellations and time crossings all trigger the same rule.
* Scanning a specific serial for an arrangeable reservation additionally
  runs the same greedy under the hypothetical issue; if that serial would
  make any *other* currently arrangeable reservation lose feasibility the
  scan is rejected with ``issue_would_break_arrangement`` and staff may try
  another unit.
* Issue handovers are idempotent by 交接单号 (``handover_no``): an exact
  re-send returns the original result; same number with changed content is
  ``409 handover_conflict``.  A partial unique index plus the shared lock
  and an immediate transaction guarantee at most one open loan per serial.
* Returns always record the actual serial, desk and time (early or
  cross-desk allowed) and immediately become the new physical anchor.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable

from .domain import ApiError, iso_time, new_id, now_iso, parse_time, require_interval
from .storage import Database, dumps, loads

# ---------------------------------------------------------------- constants
DESK_EAST = "desk_east"
DESK_WEST = "desk_west"

RES_BOOKED = "booked"
RES_ISSUED = "issued"
RES_RETURNED = "returned"
RES_CANCELLED = "cancelled"
RES_EXPIRED = "expired"

HANDOVER_OPEN = "open"
HANDOVER_RETURNED = "returned"

ARRANGEABLE = "arrangeable"
PENDING = "pending_coordination"
ARRANGEABLE_TEXT = "可安排"
PENDING_TEXT = "待协调"

# Per-request simulated clock used by the HTTP layer (?now=, now_at body,
# X-Now header).  Defaults to the real UTC clock.  The global op lock makes
# a plain thread-local unnecessary; a ContextVar keeps the override scoped
# to the handling thread/request.
_REQUEST_NOW: ContextVar[datetime | None] = ContextVar("receiver_request_now", default=None)


def bind_request_now(value: Any) -> datetime | None:
    """Parse and bind the per-request clock override (None clears it)."""
    if value is None or str(value).strip() == "":
        _REQUEST_NOW.set(None)
        return None
    dt = parse_time(value, "now")
    _REQUEST_NOW.set(dt)
    return dt


def canonical_hash(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_features(raw: Any) -> list[str]:
    """Canonical feature-code list (order-preserving de-duplication)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        # Allow a convenience comma/Chinese-comma separated string.
        raw = [part for part in str(raw).replace("，", ",").split(",")]
    if not isinstance(raw, list):
        raise ApiError(400, "invalid_features", "功能列表必须是字符串数组，例如 [\"fm\",\"loop\"]")
    features: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ApiError(400, "invalid_features", "功能代码必须是非空字符串")
        code = item.strip()
        if code not in features:
            features.append(code)
    return features


def _require_text(value: Any, field: str) -> str:
    if value is None or not str(value).strip():
        raise ApiError(400, "missing_field", f"缺少必填字段 {field}")
    return str(value).strip()


# ---------------------------------------------------------------- planning
def solve_chain_assignment(
    reservations: list[dict[str, Any]],
    base_states: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Find a feasible device-chain assignment.

    Each reservation info carries ``eff_start`` (agreed start, or now for a
    due-but-uncollected reservation), ``end``, ``pickup_desk``,
    ``return_desk`` and a ``features`` set.  A reservation may be appended
    to a device chain when the device supports every required feature, its
    current tail desk equals the reservation pickup desk and the effective
    start is not before the tail time (half-open, touch allowed).

    Reservations are explored in effective-start order, which is exactly the
    chronological order links must occupy on every device chain, so
    append-only DFS is complete.  Failed states are memoised to keep the
    infeasible (shortage) probes cheap.  Returns the first witness
    ``{"assignment": {rid: serial}, "chains": {serial: [rid, ...]}}`` or
    ``None``.
    """
    devices = {
        serial: dict(state)
        for serial, state in base_states.items()
        if not state.get("excluded")
    }
    if not reservations:
        return {"assignment": {}, "chains": {}}

    ordered = sorted(
        reservations,
        key=lambda r: (r["eff_start"], int(r["seq"]), r["id"]),
    )
    serials = sorted(devices)
    tail_desk = {s: devices[s]["tail_desk"] for s in serials}
    tail_at = {s: devices[s]["tail_at"] for s in serials}
    feature_sets = {s: set(devices[s]["features_set"]) for s in serials}

    assignment: dict[str, str] = {}
    chains: dict[str, list[str]] = {s: [] for s in serials}
    failed: set[tuple[Any, ...]] = set()

    def state_key(index: int) -> tuple[Any, ...]:
        return (
            index,
            tuple(
                (tail_desk[s], tail_at[s].isoformat())
                for s in serials
            ),
        )

    def dfs(index: int) -> bool:
        if index == len(ordered):
            return True
        key = state_key(index)
        if key in failed:
            return False
        r = ordered[index]
        required = r["features"]
        for serial in serials:
            if not required.issubset(feature_sets[serial]):
                continue
            if r["eff_start"] < tail_at[serial]:
                continue
            if r["pickup_desk"] != tail_desk[serial]:
                continue
            old_desk, old_at = tail_desk[serial], tail_at[serial]
            tail_desk[serial] = r["return_desk"]
            tail_at[serial] = r["end"]
            assignment[r["id"]] = serial
            chains[serial].append(r["id"])
            if dfs(index + 1):
                return True
            chains[serial].pop()
            del assignment[r["id"]]
            tail_desk[serial] = old_desk
            tail_at[serial] = old_at
        failed.add(key)
        return False

    if dfs(0):
        return {
            "assignment": dict(assignment),
            "chains": {s: list(rids) for s, rids in chains.items() if rids},
        }
    return None


class ReceiverService:
    def __init__(self, db: Database, op_lock: threading.RLock | None = None) -> None:
        self.db = db
        self.op_lock = op_lock or threading.RLock()

    # ------------------------------------------------------------- infra
    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.db.conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        cur = self.db.conn.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def _txn(self, fn: Callable[[], Any]) -> Any:
        """Atomic write with savepoint support for nested use cases
        (e.g. the booking cancel transaction cascading into receivers)."""
        with self.db.lock:
            nested = bool(self.db.conn.in_transaction)
            if nested:
                point = f"sp_rcv_{id(fn)}_{threading.get_ident()}"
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

    def _now(self, now: datetime | None = None) -> datetime:
        if now is not None:
            return now
        override = _REQUEST_NOW.get()
        if override is not None:
            return override
        return datetime.now(timezone.utc)

    # ------------------------------------------------------------- desks
    def ensure_desk(self, desk_id: str, name: str | None = None) -> None:
        self.db.conn.execute(
            "INSERT OR IGNORE INTO receiver_desks(desk_id,name,created_at) VALUES(?,?,?)",
            (desk_id, name or desk_id, now_iso()),
        )
        if name:
            self.db.conn.execute(
                "UPDATE receiver_desks SET name=COALESCE(name,?) WHERE desk_id=? AND name IS NULL",
                (name, desk_id),
            )

    def register_desk(self, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        desk_id = _require_text(body.get("desk_id") or body.get("id"), "desk_id")
        name = body.get("name") or body.get("desk_name") or desk_id
        existing = self._one("SELECT * FROM receiver_desks WHERE desk_id=?", (desk_id,))
        timestamp = now_iso()

        def _write() -> None:
            if existing is None:
                self.db.conn.execute(
                    "INSERT INTO receiver_desks(desk_id,name,created_at) VALUES(?,?,?)",
                    (desk_id, str(name), timestamp),
                )
            else:
                self.db.conn.execute(
                    "UPDATE receiver_desks SET name=? WHERE desk_id=?",
                    (str(name), desk_id),
                )

        self._txn(_write)
        return self.get_desk(desk_id), existing is None

    def get_desk(self, desk_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM receiver_desks WHERE desk_id=?", (desk_id,))
        if row is None:
            # Auto-vivified references are still queryable as a desk.
            return {"desk_id": desk_id, "name": desk_id, "created_at": None,
                    "device_count": 0, "available_count": 0, "open_loan_count": 0}
        return self._desk_public(row)

    def _desk_public(self, row: dict[str, Any]) -> dict[str, Any]:
        devices = self._all("SELECT status FROM receiver_devices WHERE desk_id=?", (row["desk_id"],))
        open_loans = self._one(
            "SELECT COUNT(*) AS n FROM receiver_handovers WHERE status='open' "
            "AND (pickup_desk_id=? OR actual_return_desk_id=?)",
            (row["desk_id"], row["desk_id"]),
        )["n"]
        return {
            "desk_id": row["desk_id"],
            "name": row.get("name") or row["desk_id"],
            "created_at": row["created_at"],
            "device_count": len(devices),
            "available_count": sum(1 for d in devices if d["status"] == "available"),
            "open_loan_handovers_touching_desk": int(open_loans),
        }

    def list_desks(self) -> dict[str, Any]:
        rows = self._all("SELECT * FROM receiver_desks ORDER BY created_at, desk_id")
        desks = [self._desk_public(row) for row in rows]
        # Include desks that only appear on devices/reservations/returns.
        known = {d["desk_id"] for d in desks}
        extra_ids = {
            r["desk_id"] for r in self._all("SELECT DISTINCT desk_id AS desk_id FROM receiver_devices")
        } | {
            r["pickup_desk_id"] for r in self._all("SELECT DISTINCT pickup_desk_id AS pickup_desk_id FROM receiver_reservations")
        } | {
            r["return_desk_id"] for r in self._all("SELECT DISTINCT return_desk_id AS return_desk_id FROM receiver_reservations")
        } | {
            r["actual_return_desk_id"] for r in self._all(
                "SELECT DISTINCT actual_return_desk_id AS actual_return_desk_id FROM receiver_handovers "
                "WHERE actual_return_desk_id IS NOT NULL")
        }
        for desk_id in sorted(extra_ids - known):
            desks.append(self.get_desk(desk_id))
        return {"desks": desks, "count": len(desks)}

    # ------------------------------------------------------------- devices
    def register_device(self, body: dict[str, Any]) -> dict[str, Any]:
        serial = _require_text(body.get("serial_no") or body.get("serial"), "serial_no")
        features = normalize_features(body.get("features") or body.get("feature_list") or [])
        desk_id = _require_text(
            body.get("desk_id") or body.get("current_desk_id") or body.get("current_desk"),
            "desk_id",
        )
        desk_name = body.get("desk_name") or body.get("desk")
        if self._one("SELECT serial_no FROM receiver_devices WHERE serial_no=?", (serial,)):
            raise ApiError(
                409, "receiver_device_exists",
                f"设备序列号已登记: {serial}",
                {"serial_no": serial},
            )
        timestamp = now_iso()

        def _write() -> None:
            self.ensure_desk(desk_id, str(desk_name) if desk_name else None)
            self.db.conn.execute(
                "INSERT INTO receiver_devices(serial_no,features_json,desk_id,status,note,"
                "location_since_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (serial, dumps(features), desk_id, "available", body.get("note"),
                 timestamp, timestamp, timestamp),
            )

        self._txn(_write)
        return self.get_device(serial)

    def move_device_location(self, serial: str, body: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        now = self._now(now)
        device = self._require_device(serial)
        open_ho = self._one(
            "SELECT handover_no FROM receiver_handovers WHERE serial_no=? AND status='open'",
            (serial,),
        )
        if device["status"] == "lent" or open_ho is not None:
            raise ApiError(
                409, "device_lent_cannot_move",
                "设备已借出，不能直接登记移位；实物位置以归还记录为准",
                {"serial_no": serial, "active_handover_no": open_ho["handover_no"] if open_ho else None},
            )
        desk_id = _require_text(body.get("desk_id") or body.get("location_desk_id"), "desk_id")
        at = parse_time(body.get("at") or body.get("located_at") or iso_time(now), "at")
        timestamp = now_iso()

        def _write() -> None:
            self.ensure_desk(desk_id)
            self.db.conn.execute(
                "UPDATE receiver_devices SET desk_id=?, location_since_at=?, updated_at=? WHERE serial_no=?",
                (desk_id, iso_time(at), timestamp, serial),
            )

        self._txn(_write)
        return self.get_device(serial)

    def _require_device(self, serial: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM receiver_devices WHERE serial_no=?", (serial,))
        if row is None:
            raise ApiError(404, "receiver_device_not_found", f"设备未登记: {serial}", {"serial_no": serial})
        return row

    def _device_public(self, row: dict[str, Any]) -> dict[str, Any]:
        features = loads(row["features_json"], [])
        open_ho = self._one(
            "SELECT * FROM receiver_handovers WHERE serial_no=? AND status='open' ORDER BY issued_at DESC",
            (row["serial_no"],),
        )
        if open_ho is not None:
            location = {
                "kind": "with_borrower",
                "desk_id": row["desk_id"],  # scan-out (pickup) desk snapshot
                "pickup_desk_id": open_ho["pickup_desk_id"],
                "handover_no": open_ho["handover_no"],
                "reservation_id": open_ho["reservation_id"],
                "booking_id": open_ho["booking_id"],
                "issued_at": open_ho["issued_at"],
                "agreed_return_desk_id": open_ho["return_desk_id"],
                "agreed_end_at": open_ho["planned_end_at"],
            }
        else:
            location = {
                "kind": "at_desk",
                "desk_id": row["desk_id"],
                "since_at": row["location_since_at"],
            }
        return {
            "serial_no": row["serial_no"],
            "features": features,
            "feature_count": len(features),
            "desk_id": row["desk_id"],
            "status": row["status"],
            "note": row.get("note"),
            "location_since_at": row["location_since_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            # Physical truth is deliberately separate from reservation
            # arrangement: at_desk vs currently lent to a booking/handover.
            "location": location,
            "active_handover": self._handover_public(open_ho) if open_ho is not None else None,
        }

    def get_device(self, serial: str) -> dict[str, Any]:
        return self._device_public(self._require_device(serial))

    def list_devices(
        self,
        desk_id: str | None = None,
        status: str | None = None,
        feature: str | None = None,
        serial_no: str | None = None,
    ) -> dict[str, Any]:
        sql = "SELECT * FROM receiver_devices WHERE 1=1"
        params: list[Any] = []
        if desk_id:
            sql += " AND desk_id=?"
            params.append(desk_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        if serial_no:
            sql += " AND serial_no LIKE ?"
            params.append(f"%{serial_no}%")
        sql += " ORDER BY serial_no"
        rows = self._all(sql, tuple(params))
        devices = [self._device_public(row) for row in rows]
        if feature:
            devices = [d for d in devices if feature in d["features"]]
        return {"devices": devices, "count": len(devices)}

    # ------------------------------------------------------------- reservations
    def create_reservation(self, body: dict[str, Any], now: datetime | None = None) -> tuple[dict[str, Any], bool]:
        now = self._now(now)
        booking_id = _require_text(body.get("booking_id"), "booking_id")
        booking = self._one("SELECT * FROM tour_bookings WHERE booking_id=?", (booking_id,))
        if booking is None:
            raise ApiError(404, "booking_not_found", f"报名号不存在，不能绑定设备预约: {booking_id}")
        if booking["status"] != "active":
            raise ApiError(
                409, "booking_not_active",
                f"报名号已{('取消' if booking['status'] == 'cancelled' else booking['status'])}，不能新建设备预约",
                {"booking_id": booking_id, "booking_status": booking["status"]},
            )
        features = normalize_features(
            body.get("features") or body.get("required_features") or body.get("feature_requirements") or []
        )
        pickup = _require_text(
            body.get("pickup_desk_id") or body.get("pickup_desk") or body.get("from_desk") or body.get("pickup"),
            "pickup_desk_id",
        )
        ret_desk = _require_text(
            body.get("return_desk_id") or body.get("return_desk") or body.get("to_desk") or body.get("return_desk"),
            "return_desk_id",
        )
        start, end = require_interval(
            body.get("start_at") or body.get("start"),
            body.get("end_at") or body.get("end"),
        )

        idem = body.get("idempotency_key") or body.get("idempotencyKey")
        if idem:
            existing = self._one(
                "SELECT reservation_id FROM receiver_reservations WHERE idempotency_key=?", (str(idem),)
            )
            if existing:
                return self.get_reservation(existing["reservation_id"], now=now), False

        reservation_id = body.get("reservation_id") or new_id("rsv")
        reservation_id = str(reservation_id)
        if self._one("SELECT reservation_id FROM receiver_reservations WHERE reservation_id=?", (reservation_id,)):
            raise ApiError(409, "reservation_exists", f"预约 ID 已存在: {reservation_id}")

        timestamp = now_iso()

        def _write() -> None:
            self.ensure_desk(pickup, body.get("pickup_desk_name"))
            self.ensure_desk(ret_desk, body.get("return_desk_name"))
            self.db.conn.execute(
                "INSERT INTO receiver_reservations(reservation_id,booking_id,features_json,"
                "pickup_desk_id,return_desk_id,start_at,end_at,status,idempotency_key,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (reservation_id, booking_id, dumps(features), pickup, ret_desk,
                 iso_time(start), iso_time(end), RES_BOOKED, str(idem) if idem else None,
                 timestamp, timestamp),
            )

        self._txn(_write)
        return self.get_reservation(reservation_id, now=now), True

    def _require_reservation(self, reservation_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT * FROM receiver_reservations WHERE reservation_id=?", (reservation_id,)
        )
        if row is None:
            raise ApiError(404, "receiver_reservation_not_found", f"设备预约不存在: {reservation_id}")
        return row

    def _reservation_public(self, row: dict[str, Any]) -> dict[str, Any]:
        booking = self._one(
            "SELECT booking_id, leader_name, contact, status FROM tour_bookings WHERE booking_id=?",
            (row["booking_id"],),
        )
        return {
            "reservation_id": row["reservation_id"],
            "priority_seq": int(row["priority_seq"]),
            "booking_id": row["booking_id"],
            "booking": dict(booking) if booking else {"booking_id": row["booking_id"], "status": "missing"},
            "features": loads(row["features_json"], []),
            "pickup_desk_id": row["pickup_desk_id"],
            "return_desk_id": row["return_desk_id"],
            "start_at": row["start_at"],
            "end_at": row["end_at"],
            "status": row["status"],
            "cancel_reason": row.get("cancel_reason"),
            "handover_no": row.get("handover_no"),
            "idempotency_key": row.get("idempotency_key"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _expire_due(self, now: datetime) -> int:
        cutoff = iso_time(now)

        def _write() -> int:
            cur = self.db.conn.execute(
                "UPDATE receiver_reservations SET status=?, updated_at=? "
                "WHERE status=? AND end_at <= ?",
                (RES_EXPIRED, now_iso(), RES_BOOKED, cutoff),
            )
            return int(cur.rowcount or 0)

        return int(self._txn(_write) or 0)

    @staticmethod
    def _rinfo(row: dict[str, Any], now: datetime) -> dict[str, Any]:
        start = parse_time(row["start_at"], "start_at")
        end = parse_time(row["end_at"], "end_at")
        assert start is not None and end is not None
        return {
            "id": row["reservation_id"],
            "seq": int(row["priority_seq"]),
            "features": set(loads(row["features_json"], [])),
            "pickup_desk": row["pickup_desk_id"],
            "return_desk": row["return_desk_id"],
            "start": start,
            "end": end,
            # Due-but-uncollected reservations are judged from now onward.
            "eff_start": start if start > now else now,
            "row": row,
        }

    def _device_planning_states(
        self, now: datetime, simulate: dict[str, Any] | None = None
    ) -> dict[str, dict[str, Any]]:
        devices = self._all("SELECT * FROM receiver_devices ORDER BY serial_no")
        open_handovers = self._all(
            "SELECT * FROM receiver_handovers WHERE status=?", (HANDOVER_OPEN,)
        )
        ho_by_serial: dict[str, dict[str, Any]] = {}
        for ho in open_handovers:  # partial unique index => at most one
            ho_by_serial[ho["serial_no"]] = ho

        states: dict[str, dict[str, Any]] = {}
        sim_serial = simulate["serial_no"] if simulate else None
        sim_rinfo = simulate.get("reservation") if simulate else None
        for device in devices:
            serial = device["serial_no"]
            base: dict[str, Any] = {
                "serial_no": serial,
                "features_set": set(loads(device["features_json"], [])),
                "device_row": device,
            }
            if sim_serial is not None and serial == sim_serial and sim_rinfo is not None:
                # Hypothetical scan-out: the unit is fixed to this reservation
                # and its predicted tail is the agreed return desk at end.
                base.update({
                    "excluded": False,
                    "tail_desk": sim_rinfo["return_desk"],
                    "tail_at": sim_rinfo["end"],
                    "anchor": {
                        "kind": "simulated_issue",
                        "reservation_id": sim_rinfo["id"],
                        "handover_no": simulate.get("handover_no"),
                    },
                })
                states[serial] = base
                continue
            ho = ho_by_serial.get(serial)
            if ho is not None:
                end = parse_time(ho["planned_end_at"], "planned_end_at")
                assert end is not None
                if now >= end:
                    # Lent past the agreed end and not returned: its physical
                    # location is unknown, so it leaves the arrangement pool.
                    base.update({
                        "excluded": True,
                        "exclude_reason": "overdue_open_loan",
                        "tail_desk": ho["return_desk_id"],
                        "tail_at": end,
                        "anchor": {"kind": "overdue_loan", "handover_no": ho["handover_no"]},
                    })
                else:
                    base.update({
                        "excluded": False,
                        "tail_desk": ho["return_desk_id"],
                        "tail_at": end,
                        "anchor": {
                            "kind": "open_loan",
                            "handover_no": ho["handover_no"],
                            "reservation_id": ho["reservation_id"],
                            "issued_at": ho["issued_at"],
                        },
                    })
            else:
                since = parse_time(device["location_since_at"] or device["created_at"], "location_since_at")
                assert since is not None
                base.update({
                    "excluded": False,
                    "tail_desk": device["desk_id"],
                    "tail_at": since,
                    "anchor": {"kind": "device_location", "desk_id": device["desk_id"]},
                })
            states[serial] = base
        return states

    def _flow_view(
        self,
        r: dict[str, Any],
        serial: str,
        solution: dict[str, Any],
        states: dict[str, dict[str, Any]],
        kept: list[dict[str, Any]],
    ) -> dict[str, Any]:
        chain_rids = solution["chains"].get(serial, [r["id"]])
        position = chain_rids.index(r["id"]) + 1
        state = states[serial]
        if position > 1:
            prev_id = chain_rids[position - 2]
            prev = next((k for k in kept if k["id"] == prev_id), None)
            source: dict[str, Any] = {
                "kind": "predicted_reservation",
                "reservation_id": prev_id,
                "desk_id": prev["return_desk"] if prev else state["tail_desk"],
                "available_at": iso_time(prev["end"]) if prev else iso_time(state["tail_at"]),
            }
        else:
            anchor = state.get("anchor", {"kind": "device_location"})
            source = {
                "kind": anchor.get("kind", "device_location"),
                "desk_id": state["tail_desk"],
                "available_at": iso_time(state["tail_at"]),
                **{k: v for k, v in anchor.items() if k in ("handover_no", "reservation_id")},
            }
        return {
            "serial_no": serial,
            "pickup_desk_id": r["pickup_desk"],
            "pickup_at": iso_time(r["eff_start"]),
            "agreed_start_at": iso_time(r["start"]),
            "return_desk_id": r["return_desk"],
            "return_at": iso_time(r["end"]),
            "source": source,
            "chain_position": position,
            "chain_length": len(chain_rids),
        }

    def evaluate(
        self,
        now: datetime | None = None,
        simulate_issue: dict[str, Any] | None = None,
        persist_expiry: bool = True,
    ) -> dict[str, Any]:
        """Re-derive arrangement for every valid (booked, unexpired) reservation.

        ``simulate_issue`` is ``{"reservation": rinfo, "serial_no": ...}`` and
        evaluates the world as if that scan had just happened (used by the
        issuance safety check).
        """
        now = self._now(now)
        if persist_expiry:
            self._expire_due(now)

        rows = self._all(
            "SELECT * FROM receiver_reservations ORDER BY priority_seq, reservation_id"
        )
        active: list[dict[str, Any]] = []
        for row in rows:
            if row["status"] != RES_BOOKED:
                continue
            end = parse_time(row["end_at"], "end_at")
            assert end is not None
            if now >= end:
                continue
            active.append(self._rinfo(row, now))

        sim_rid = simulate_issue["reservation"]["id"] if simulate_issue else None
        pending = [r for r in active if r["id"] != sim_rid]
        states = self._device_planning_states(now, simulate_issue)

        kept: list[dict[str, Any]] = []
        solution: dict[str, Any] | None = None
        arrangement: dict[str, str] = {}
        for r in pending:  # priority order = first registration order
            witness = solve_chain_assignment(kept + [r], states)
            if witness is not None:
                kept.append(r)
                solution = witness
                arrangement[r["id"]] = ARRANGEABLE
            else:
                arrangement[r["id"]] = PENDING

        flows: list[dict[str, Any]] = []
        flow_by_rid: dict[str, dict[str, Any]] = {}
        if solution is not None:
            for serial, rids in solution["chains"].items():
                chain_steps = []
                for rid in rids:
                    rinfo = next(k for k in kept if k["id"] == rid)
                    flow = self._flow_view(rinfo, serial, solution, states, kept)
                    flow_by_rid[rid] = flow
                    chain_steps.append({
                        "reservation_id": rid,
                        "pickup_desk_id": rinfo["pickup_desk"],
                        "start_at": iso_time(rinfo["eff_start"]),
                        "return_desk_id": rinfo["return_desk"],
                        "end_at": iso_time(rinfo["end"]),
                    })
                flows.append({"serial_no": serial, "chain": chain_steps})

        items: list[dict[str, Any]] = []
        counts = {ARRANGEABLE: 0, PENDING: 0}
        for r in active:
            if r["id"] == sim_rid:
                continue
            code = arrangement.get(r["id"], PENDING)
            counts[code] += 1
            view = self._reservation_public(r["row"])
            view["arrangement"] = code
            view["arrangement_text"] = ARRANGEABLE_TEXT if code == ARRANGEABLE else PENDING_TEXT
            view["is_arrangeable"] = code == ARRANGEABLE
            # Predicted device flow is only exposed for arrangeable rows.
            view["predicted_flow"] = flow_by_rid.get(r["id"]) if code == ARRANGEABLE else None
            if code == PENDING:
                view["coordination_reason"] = "no_feasible_device_chain_under_priority"
            items.append(view)

        return {
            "now": iso_time(now),
            "items": items,
            "by_id": {item["reservation_id"]: item for item in items},
            "counts": {
                "arrangeable": counts[ARRANGEABLE],
                "pending_coordination": counts[PENDING],
                "total_valid": len(items),
            },
            "flows": flows,
        }

    def list_reservations(
        self,
        status: str | None = None,
        booking_id: str | None = None,
        arrangement: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = self._now(now)
        evaluation = self.evaluate(now=now)
        sql = "SELECT * FROM receiver_reservations WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if booking_id:
            sql += " AND booking_id=?"
            params.append(booking_id)
        sql += " ORDER BY priority_seq, reservation_id"
        rows = self._all(sql, tuple(params))

        arrangement = {
            "arrangeable": ARRANGEABLE, "可安排": ARRANGEABLE, "ok": ARRANGEABLE,
            "pending": PENDING, "pending_coordination": PENDING,
            "coordination": PENDING, "待协调": PENDING,
        }.get(str(arrangement).strip().lower() if arrangement else "", arrangement)
        if arrangement not in (ARRANGEABLE, PENDING):
            arrangement = None

        result: list[dict[str, Any]] = []
        for row in rows:
            view = self._reservation_public(row)
            if row["status"] == RES_BOOKED:
                assessed = evaluation["by_id"].get(row["reservation_id"])
                if assessed is not None:
                    view["arrangement"] = assessed["arrangement"]
                    view["arrangement_text"] = assessed["arrangement_text"]
                    view["is_arrangeable"] = assessed["is_arrangeable"]
                    view["predicted_flow"] = assessed["predicted_flow"]
                    if assessed["arrangement"] == PENDING:
                        view["coordination_reason"] = assessed.get("coordination_reason")
                else:
                    # Expired between expiry refresh and select (clock edge).
                    view["arrangement"] = None
                    view["arrangement_text"] = None
                    view["is_arrangeable"] = False
                    view["predicted_flow"] = None
            else:
                view["arrangement"] = None
                view["arrangement_text"] = None
                view["is_arrangeable"] = False
                view["predicted_flow"] = None
            if arrangement in (ARRANGEABLE, PENDING):
                if view.get("arrangement") != arrangement:
                    continue
            result.append(view)
        return {"reservations": result, "count": len(result), "now": evaluation["now"],
                "arrangement_counts": evaluation["counts"]}

    def get_reservation(self, reservation_id: str, now: datetime | None = None) -> dict[str, Any]:
        now = self._now(now)
        # Advance expiry first so the returned status is never a stale
        # "booked" row after the agreed end has passed.
        self._expire_due(now)
        row = self._require_reservation(reservation_id)
        view = self._reservation_public(row)
        if row["status"] == RES_BOOKED:
            evaluation = self.evaluate(now=now, persist_expiry=False)
            assessed = evaluation["by_id"].get(reservation_id)
            if assessed is not None:
                view.update({
                    "arrangement": assessed["arrangement"],
                    "arrangement_text": assessed["arrangement_text"],
                    "is_arrangeable": assessed["is_arrangeable"],
                    "predicted_flow": assessed["predicted_flow"],
                    "coordination_reason": assessed.get("coordination_reason"),
                })
            else:
                view.update({"arrangement": None, "arrangement_text": None,
                             "is_arrangeable": False, "predicted_flow": None})
        else:
            view.update({"arrangement": None, "arrangement_text": None,
                         "is_arrangeable": False, "predicted_flow": None})
        if row.get("handover_no"):
            ho = self._one(
                "SELECT * FROM receiver_handovers WHERE handover_no=?", (row["handover_no"],)
            )
            if ho is not None:
                view["handover"] = self._handover_public(ho)
        return view

    def cancel_reservation(self, reservation_id: str, body: dict[str, Any] | None = None,
                           now: datetime | None = None) -> dict[str, Any]:
        body = body or {}
        now = self._now(now)
        self._expire_due(now)
        row = self._require_reservation(reservation_id)
        if row["status"] == RES_CANCELLED:
            return self.get_reservation(reservation_id, now=now)  # idempotent
        if row["status"] == RES_EXPIRED:
            raise ApiError(409, "reservation_expired", "预约已到约定结束时间而未取机，已失效，不能撤销")
        if row["status"] in (RES_ISSUED, RES_RETURNED):
            raise ApiError(
                409, "reservation_already_issued",
                "设备已发出，不能撤销预约；未归还记录仍须按实际归还办理",
                {"reservation_id": reservation_id, "handover_no": row.get("handover_no")},
            )
        reason = str(body.get("reason") or body.get("cancel_reason") or "staff_cancelled")
        timestamp = now_iso()

        def _write() -> None:
            self.db.conn.execute(
                "UPDATE receiver_reservations SET status=?, cancel_reason=?, updated_at=? "
                "WHERE reservation_id=? AND status=?",
                (RES_CANCELLED, f"staff_cancelled:{reason}", timestamp,
                 reservation_id, RES_BOOKED),
            )

        self._txn(_write)
        return self.get_reservation(reservation_id, now=now)

    def cascade_cancel_for_booking(self, booking_id: str, timestamp: str) -> int:
        """Cancel every not-yet-picked reservation of a unsubscribing booking.

        Runs inside the booking cancel transaction (same connection).  Issued
        reservations and their open handovers are intentionally untouched:
        lent devices must still be returned.
        """
        cur = self.db.conn.execute(
            "UPDATE receiver_reservations SET status=?, cancel_reason=?, updated_at=? "
            "WHERE booking_id=? AND status=?",
            (RES_CANCELLED, "booking_cancelled", timestamp, booking_id, RES_BOOKED),
        )
        return int(cur.rowcount or 0)

    # ------------------------------------------------------------- handovers
    def _handover_public(self, ho: dict[str, Any]) -> dict[str, Any]:
        ret = None
        if ho.get("return_record_id"):
            ret = self._one(
                "SELECT * FROM receiver_returns WHERE return_id=?", (ho["return_record_id"],)
            )
        return {
            "handover_no": ho["handover_no"],
            "loan_id": ho["loan_id"],
            "reservation_id": ho["reservation_id"],
            "booking_id": ho["booking_id"],
            "serial_no": ho["serial_no"],
            "features": loads(ho["features_json"], []),
            "pickup_desk_id": ho["pickup_desk_id"],
            "return_desk_id": ho["return_desk_id"],
            "planned_start_at": ho["planned_start_at"],
            "planned_end_at": ho["planned_end_at"],
            "issued_at": ho["issued_at"],
            "operator": ho.get("operator"),
            "note": ho.get("note"),
            "status": ho["status"],
            "created_at": ho["created_at"],
            "returned_at": ho.get("returned_at"),
            "actual_return_desk_id": ho.get("actual_return_desk_id"),
            "return_note": ho.get("return_note"),
            "return_record_id": ho.get("return_record_id"),
            "return_record": dict(ret) if ret else None,
        }

    def get_handover(self, handover_no: str) -> dict[str, Any]:
        ho = self._one("SELECT * FROM receiver_handovers WHERE handover_no=?", (handover_no,))
        if ho is None:
            raise ApiError(404, "handover_not_found", f"交接单不存在: {handover_no}")
        return self._handover_public(ho)

    def list_handovers(
        self,
        status: str | None = None,
        serial_no: str | None = None,
        booking_id: str | None = None,
        reservation_id: str | None = None,
    ) -> dict[str, Any]:
        sql = "SELECT * FROM receiver_handovers WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if serial_no:
            sql += " AND serial_no=?"
            params.append(serial_no)
        if booking_id:
            sql += " AND booking_id=?"
            params.append(booking_id)
        if reservation_id:
            sql += " AND reservation_id=?"
            params.append(reservation_id)
        sql += " ORDER BY created_at, handover_no"
        rows = self._all(sql, tuple(params))
        return {"handovers": [self._handover_public(row) for row in rows], "count": len(rows)}

    # ------------------------------------------------------------- scan issue
    def issue_handover(
        self, body: dict[str, Any], now: datetime | None = None
    ) -> tuple[dict[str, Any], bool]:
        now = self._now(now)
        handover_no = _require_text(
            body.get("handover_no") or body.get("handover_number") or body.get("idempotency_key"),
            "handover_no",
        )
        payload_hash = canonical_hash(body)

        # 1) Idempotency by 交接单号.  Exact replay returns the original
        #    result without re-running any rule; changed content conflicts.
        existing = self._one(
            "SELECT * FROM receiver_handovers WHERE handover_no=?", (handover_no,)
        )
        if existing is not None:
            if existing["payload_hash"] == payload_hash:
                result = self.get_handover(handover_no)
                result["replayed"] = True
                return result, False
            raise ApiError(
                409, "handover_conflict",
                f"交接单号 {handover_no} 已使用且提交内容不同，原交接记录保留",
                {
                    "handover_no": handover_no,
                    "existing_hash": existing["payload_hash"],
                    "incoming_hash": payload_hash,
                    "existing": self._handover_public(existing),
                },
            )

        reservation_id = _require_text(body.get("reservation_id"), "reservation_id")
        serial = _require_text(body.get("serial_no") or body.get("serial"), "serial_no")
        operator = body.get("operator") or body.get("staff") or body.get("operator_id")
        note = body.get("note")
        issued_at = parse_time(
            body.get("issued_at") or body.get("issued_at_actual") or iso_time(now),
            "issued_at",
        )
        assert issued_at is not None

        # 2) Reservation state and pick-up window [start, end).
        self._expire_due(now)
        rrow = self._require_reservation(reservation_id)
        if rrow["status"] == RES_CANCELLED:
            raise ApiError(409, "reservation_cancelled", "预约已撤销，不能发放设备")
        if rrow["status"] == RES_EXPIRED or now >= parse_time(rrow["end_at"], "end_at"):
            raise ApiError(
                409, "outside_pickup_window",
                "预约已到约定结束时间且未取机，预约失效，不能发放",
                {"phase": "after_end", "start_at": rrow["start_at"], "end_at": rrow["end_at"], "now": iso_time(now)},
            )
        if rrow["status"] in (RES_ISSUED, RES_RETURNED) or rrow.get("handover_no"):
            raise ApiError(
                409, "reservation_already_issued",
                "该预约已经发出设备，不能重复发放",
                {"reservation_id": reservation_id, "handover_no": rrow.get("handover_no")},
            )
        if rrow["status"] != RES_BOOKED:
            raise ApiError(409, "reservation_not_pickable", f"预约状态 {rrow['status']} 不能取机")
        rstart = parse_time(rrow["start_at"], "start_at")
        rend = parse_time(rrow["end_at"], "end_at")
        assert rstart is not None and rend is not None
        if now < rstart:
            raise ApiError(
                409, "outside_pickup_window",
                "还未到约定开始时间，不能扫描发放",
                {"phase": "before_start", "start_at": rrow["start_at"], "end_at": rrow["end_at"], "now": iso_time(now)},
            )

        # 3) The reservation must currently be 可安排 under the priority rule.
        evaluation = self.evaluate(now=now)
        assessed = evaluation["by_id"].get(reservation_id)
        if assessed is None or not assessed["is_arrangeable"]:
            raise ApiError(
                409, "reservation_not_arrangeable",
                "该预约当前为「待协调」，没有可行的设备流转安排，不能扫码发放；请先协调设备",
                {
                    "reservation_id": reservation_id,
                    "arrangement": assessed["arrangement"] if assessed else None,
                    "counts": evaluation["counts"],
                },
            )

        # 4) The scanned unit must exist, satisfy every feature itself, be
        #    physically at the pickup desk and be free.
        device = self._require_device(serial)
        required_features = loads(rrow["features_json"], [])
        device_features = loads(device["features_json"], [])
        missing = [f for f in required_features if f not in device_features]
        if missing:
            raise ApiError(
                409, "device_feature_mismatch",
                "该序列号不满足预约要求的全部功能（多项功能须由同一台设备满足）",
                {"serial_no": serial, "required_features": required_features,
                 "device_features": device_features, "missing_features": missing},
            )
        open_ho = self._one(
            "SELECT handover_no FROM receiver_handovers WHERE serial_no=? AND status='open'",
            (serial,),
        )
        if open_ho is not None or device["status"] == "lent":
            raise ApiError(
                409, "device_already_lent",
                "该设备已有未归还借出记录，并发扫码只可能办成一笔借出",
                {"serial_no": serial, "active_handover_no": open_ho["handover_no"] if open_ho else None},
            )
        if device["desk_id"] != rrow["pickup_desk_id"]:
            raise ApiError(
                409, "device_not_at_pickup_desk",
                "扫描设备当前不在预约取机台，不能发放",
                {
                    "serial_no": serial,
                    "device_desk_id": device["desk_id"],
                    "pickup_desk_id": rrow["pickup_desk_id"],
                    "device_location": self._device_public(device)["location"],
                },
            )

        # 5) Global protection: would issuing THIS serial strip a feasible
        #    arrangement from any other currently arrangeable reservation?
        rinfo = self._rinfo(rrow, now)
        after = self.evaluate(now=now, simulate_issue={"reservation": rinfo, "serial_no": serial})
        lost: list[dict[str, Any]] = []
        for other_id, other in evaluation["by_id"].items():
            if other_id == reservation_id or not other["is_arrangeable"]:
                continue
            after_item = after["by_id"].get(other_id)
            if after_item is None or not after_item["is_arrangeable"]:
                lost.append({
                    "reservation_id": other_id,
                    "priority_seq": other["priority_seq"],
                    "booking_id": other["booking_id"],
                    "pickup_desk_id": other["pickup_desk_id"],
                    "return_desk_id": other["return_desk_id"],
                    "start_at": other["start_at"],
                    "end_at": other["end_at"],
                })
        if lost:
            raise ApiError(
                409, "issue_would_break_arrangement",
                "发出该序列号会令其他当前可安排的预约失去可行安排；请换一台设备再扫",
                {"serial_no": serial, "reservation_id": reservation_id,
                 "lost_reservation_ids": [item["reservation_id"] for item in lost],
                 "lost_reservations": lost},
            )

        # 6) Commit the handover, device state and reservation transition in
        #    one transaction.  The partial unique index is the final race
        #    guard for concurrent scans of the same serial.
        loan_id = new_id("rloan")
        timestamp = now_iso()

        def _write() -> None:
            self.db.conn.execute(
                "INSERT INTO receiver_handovers(handover_no,loan_id,reservation_id,booking_id,"
                "serial_no,pickup_desk_id,return_desk_id,planned_start_at,planned_end_at,"
                "features_json,issued_at,operator,note,payload_hash,request_json,status,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    handover_no, loan_id, reservation_id, rrow["booking_id"], serial,
                    rrow["pickup_desk_id"], rrow["return_desk_id"], rrow["start_at"], rrow["end_at"],
                    rrow["features_json"], iso_time(issued_at),
                    str(operator) if operator is not None else None,
                    str(note) if note is not None else None,
                    payload_hash, dumps(body), HANDOVER_OPEN, timestamp,
                ),
            )
            dev_cur = self.db.conn.execute(
                "UPDATE receiver_devices SET status='lent', updated_at=? "
                "WHERE serial_no=? AND status='available'",
                (timestamp, serial),
            )
            if int(dev_cur.rowcount or 0) != 1:
                raise ApiError(409, "device_already_lent", "设备状态已变化，发放未完成",
                               {"serial_no": serial})
            rsv_cur = self.db.conn.execute(
                "UPDATE receiver_reservations SET status=?, handover_no=?, updated_at=? "
                "WHERE reservation_id=? AND status=?",
                (RES_ISSUED, handover_no, timestamp, reservation_id, RES_BOOKED),
            )
            if int(rsv_cur.rowcount or 0) != 1:
                raise ApiError(409, "reservation_not_pickable", "预约状态已变化，发放未完成",
                                {"reservation_id": reservation_id})

        try:
            self._txn(_write)
        except sqlite3.IntegrityError as exc:
            winner = self._one(
                "SELECT * FROM receiver_handovers WHERE handover_no=?", (handover_no,)
            )
            if winner is not None:
                if winner["payload_hash"] == payload_hash:
                    result = self.get_handover(handover_no)
                    result["replayed"] = True
                    return result, False
                raise ApiError(409, "handover_conflict",
                               f"交接单号 {handover_no} 已存在且内容不同",
                               {"handover_no": handover_no}) from exc
            raise ApiError(
                409, "device_already_lent",
                "同一台设备的并发扫码只办成一笔借出，本次发放被拒绝",
                {"serial_no": serial},
            ) from exc

        return self.get_handover(handover_no), True

    # ------------------------------------------------------------- returns
    def return_loan(
        self,
        body: dict[str, Any] | None = None,
        handover_no: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        body = body or {}
        now = self._now(now)
        hno = (
            handover_no
            or body.get("handover_no")
            or body.get("handover_number")
            or body.get("loan_id")
        )
        hno = str(hno).strip() if hno is not None and str(hno).strip() else None
        serial_raw = body.get("serial_no") or body.get("serial")
        serial = str(serial_raw).strip() if serial_raw is not None and str(serial_raw).strip() else None
        desk_id = _require_text(
            body.get("desk_id") or body.get("actual_desk_id") or body.get("return_desk_id") or body.get("actual_return_desk_id"),
            "desk_id",
        )
        returned_at = parse_time(
            body.get("returned_at") or body.get("actual_returned_at") or body.get("returned_at_actual")
            or iso_time(now),
            "returned_at",
        )
        assert returned_at is not None
        note = body.get("note") or body.get("return_note")

        if hno is not None:
            ho = self._one("SELECT * FROM receiver_handovers WHERE handover_no=?", (hno,))
            if ho is None:
                raise ApiError(404, "handover_not_found", f"交接单不存在: {hno}")
        elif serial is not None:
            ho = self._one(
                "SELECT * FROM receiver_handovers WHERE serial_no=? AND status=? "
                "ORDER BY issued_at DESC, rowid DESC",
                (serial, HANDOVER_OPEN),
            )
            if ho is None:
                raise ApiError(
                    409, "no_open_loan_for_serial",
                    f"序列号 {serial} 当前没有未归还的借出记录",
                    {"serial_no": serial},
                )
            hno = ho["handover_no"]
        else:
            raise ApiError(400, "missing_return_target", "归还必须提供 handover_no 或 serial_no")

        # Repeated return of the same handover is idempotent and returns the
        # original return record; no second return row is created.
        if ho["status"] == HANDOVER_RETURNED:
            result = self.get_handover(hno)
            result["replayed"] = True
            return result

        return_id = new_id("ret")
        timestamp = now_iso()

        def _write() -> None:
            self.ensure_desk(desk_id)
            cur = self.db.conn.execute(
                "UPDATE receiver_handovers SET status=?, returned_at=?, actual_return_desk_id=?, "
                "return_note=?, return_record_id=? WHERE handover_no=? AND status=?",
                (HANDOVER_RETURNED, iso_time(returned_at), desk_id,
                 str(note) if note is not None else None, return_id, hno, HANDOVER_OPEN),
            )
            if int(cur.rowcount or 0) != 1:
                raise ApiError(409, "handover_not_open", f"交接单 {hno} 不是未归还状态")
            self.db.conn.execute(
                "INSERT INTO receiver_returns(return_id,handover_no,loan_id,serial_no,desk_id,"
                "returned_at,note,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (return_id, hno, ho["loan_id"], ho["serial_no"], desk_id,
                 iso_time(returned_at), str(note) if note is not None else None, timestamp),
            )
            # Physical anchor becomes the ACTUAL desk and ACTUAL time; early
            # or cross-desk returns are exactly what the planner must re-read.
            self.db.conn.execute(
                "UPDATE receiver_devices SET status='available', desk_id=?, "
                "location_since_at=?, updated_at=? WHERE serial_no=?",
                (desk_id, iso_time(returned_at), timestamp, ho["serial_no"]),
            )
            self.db.conn.execute(
                "UPDATE receiver_reservations SET status=?, updated_at=? "
                "WHERE reservation_id=? AND status=?",
                (RES_RETURNED, timestamp, ho["reservation_id"], RES_ISSUED),
            )

        self._txn(_write)
        return self.get_handover(hno)

    # ------------------------------------------------------------- board
    def board(self, now: datetime | None = None) -> dict[str, Any]:
        now = self._now(now)
        evaluation = self.evaluate(now=now)
        return {
            "now": evaluation["now"],
            "service": "cross_desk_receiver_lending",
            "desks": self.list_desks()["desks"],
            "devices": self.list_devices()["devices"],
            "reservations": self.list_reservations(now=now)["reservations"],
            "arrangement_counts": evaluation["counts"],
            "predicted_flows": evaluation["flows"],
            "open_handovers": self.list_handovers(status=HANDOVER_OPEN)["handovers"],
        }
