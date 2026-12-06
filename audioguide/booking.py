"""Accessible museum tour bookings and joint swap plans.

This module is a self-contained sub-service sharing the same SQLite database
(and the same global operation lock) as the narration handoff service.

Design notes
------------
* All mutating use cases run under the shared ``op_lock`` so conflict checks
  and writes are serialised across HTTP worker threads and the sweeper.
* Every issued pending swap plan *reserves* the seats needed to honour it.
  For a session the protected usage is the committed booking usage plus, for
  every pending plan, the plan's positive net delta on that session.  This
  guarantees that any subset of pending plans may be approved (or lapse)
  without ever overselling a session, while bookings with remaining capacity
  remain possible.
* A swap is applied as one SQLite transaction: no observer can ever see a
  partially swapped roster.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Callable

from .domain import ApiError, iso_time, new_id, now_iso, parse_time
from .storage import Database, dumps, loads

# ---------------------------------------------------------------- constants
PLAN_PENDING = "pending"
PLAN_SWAPPED = "swapped"
PLAN_INVALIDATED = "invalidated"

BOOKING_ACTIVE = "active"
BOOKING_CANCELLED = "cancelled"

DECISION_ACCEPT = "accept"
DECISION_REJECT = "reject"
DECISION_ALIASES = {
    "accept": DECISION_ACCEPT,
    "agree": DECISION_ACCEPT,
    "approved": DECISION_ACCEPT,
    "yes": DECISION_ACCEPT,
    "true": DECISION_ACCEPT,
    "同意": DECISION_ACCEPT,
    "接受": DECISION_ACCEPT,
    "reject": DECISION_REJECT,
    "deny": DECISION_REJECT,
    "decline": DECISION_REJECT,
    "no": DECISION_REJECT,
    "false": DECISION_REJECT,
    "拒绝": DECISION_REJECT,
    "驳回": DECISION_REJECT,
}

SWEEPER_INTERVAL_SECONDS = 0.25


def _require_int(value: Any, field: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "invalid_count", f"{field} 必须是非负整数") from exc
    if value < minimum:
        raise ApiError(400, "invalid_count", f"{field} 不能小于 {minimum}")
    return value


class BookingService:
    def __init__(self, db: Database, op_lock: threading.RLock | None = None) -> None:
        self.db = db
        self.op_lock = op_lock or threading.RLock()
        # Injected by the HTTP wiring after construction; the offline
        # admission service shares this database and operation lock.
        self.admissions: Any = None
        # Cross-desk receiver service: a booking unsubscribe cancels that
        # group's receiver reservations which have not yet been picked up.
        self.receivers: Any = None
        self._stop_event = threading.Event()
        self._sweeper: threading.Thread | None = None

    # ------------------------------------------------------------- infra
    def start_sweeper(self) -> None:
        """Background guard: expire pending plans when time or openings move."""
        if self._sweeper is not None:
            return
        self._stop_event.clear()
        self._sweeper = threading.Thread(
            target=self._sweep_loop, name="tour-swap-sweeper", daemon=True
        )
        self._sweeper.start()

    def stop_sweeper(self) -> None:
        self._stop_event.set()
        if self._sweeper is not None:
            self._sweeper.join(timeout=2)
            self._sweeper = None

    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(SWEEPER_INTERVAL_SECONDS):
            try:
                with self.op_lock, self.db.lock:
                    self.sweep_pending_plans()
            except Exception as exc:  # pragma: no cover - defensive
                print(f"[tour-sweeper] {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------- db helpers
    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.db.conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        cur = self.db.conn.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def _txn(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` atomically.  A SAVEPOINT is used when the connection
        already owns a transaction (the sweeper may hold an implicit one), so
        nested use cases still roll back cleanly on their own failures."""
        with self.db.lock:
            nested = self._in_transaction()
            if nested:
                point = f"sp_{id(fn)}_{threading.get_ident()}"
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

    def _in_transaction(self) -> bool:
        return bool(self.db.conn.in_transaction)

    # ------------------------------------------------------------- time
    @staticmethod
    def _parse(value: Any, field: str) -> datetime:
        dt = parse_time(value, field)
        assert dt is not None
        return dt

    @staticmethod
    def _effective_start(row: dict[str, Any], now: datetime | None = None) -> datetime:
        """Effective opening time = min(planned, actual) once the actual opening
        has happened.  A future-dated ``actual_start_at`` cannot open a session
        before that moment arrives; until then the planned time governs."""
        planned = BookingService._parse(row["planned_start_at"], "planned_start_at")
        actual = parse_time(row.get("actual_start_at"), "actual_start_at", required=False)
        if actual is None:
            return planned
        if now is not None and now < actual:
            return planned
        return min(planned, actual)

    def _is_open(self, row: dict[str, Any], now: datetime | None = None) -> bool:
        now = now or self._parse(now_iso(), "now")
        return now >= self._effective_start(row, now)

    # ------------------------------------------------------------- tour sessions
    def create_tour_session(self, body: dict[str, Any]) -> dict[str, Any]:
        title = body.get("title")
        if not title or not str(title).strip():
            raise ApiError(400, "missing_title", "讲解场次标题必填")
        start = self._parse(body.get("planned_start_at") or body.get("start_at"), "planned_start_at")
        end = self._parse(body.get("planned_end_at") or body.get("end_at"), "planned_end_at")
        if end <= start:
            raise ApiError(400, "invalid_interval", "planned_end_at 必须晚于 planned_start_at")
        regular = _require_int(
            body.get("capacity_regular", body.get("regular_capacity", body.get("regular_seats"))),
            "capacity_regular",
        )
        wheelchair = _require_int(
            body.get("capacity_wheelchair", body.get("wheelchair_capacity", body.get("wheelchair_seats"))),
            "capacity_wheelchair",
        )
        if regular + wheelchair <= 0:
            raise ApiError(400, "invalid_capacity", "普通席与轮椅位至少要有一个名额")
        actual = None
        if body.get("actual_start_at"):
            actual = self._parse(body.get("actual_start_at"), "actual_start_at")
        session_id = body.get("session_id") or new_id("tsess")
        if self._one("SELECT session_id FROM tour_sessions WHERE session_id=?", (session_id,)):
            raise ApiError(409, "tour_session_exists", f"场次 ID 已存在: {session_id}")

        def _write() -> None:
            self.db.conn.execute(
                "INSERT INTO tour_sessions(session_id,title,venue,planned_start_at,planned_end_at,"
                "actual_start_at,capacity_regular,capacity_wheelchair,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    session_id, str(title).strip(), body.get("venue"),
                    iso_time(start), iso_time(end), iso_time(actual),
                    regular, wheelchair, now_iso(),
                ),
            )

        self._txn(_write)
        return self.get_tour_session(session_id)

    def start_tour_session(self, session_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        row = self._require_tour_session(session_id)
        if row.get("actual_start_at"):
            return self.get_tour_session(session_id)  # idempotent
        actual = self._parse(body.get("actual_start_at") or now_iso(), "actual_start_at")

        def _write() -> None:
            self.db.conn.execute(
                "UPDATE tour_sessions SET actual_start_at=? WHERE session_id=?",
                (iso_time(actual), session_id),
            )

        self._txn(_write)
        # Opening a session may invalidate pending plans touching it.
        self.sweep_pending_plans()
        return self.get_tour_session(session_id)

    def _require_tour_session(self, session_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM tour_sessions WHERE session_id=?", (session_id,))
        if row is None:
            raise ApiError(404, "tour_session_not_found", f"讲解场次不存在: {session_id}")
        return row

    def _session_public(self, row: dict[str, Any]) -> dict[str, Any]:
        now = self._parse(now_iso(), "now")
        data = dict(row)
        data["effective_start_at"] = iso_time(self._effective_start(row, now))
        data["is_open"] = self._is_open(row, now)
        return data

    def list_tour_sessions(self, include_open: bool = True) -> dict[str, Any]:
        rows = self._all("SELECT * FROM tour_sessions ORDER BY planned_start_at, session_id")
        sessions = []
        for row in rows:
            pub = self._session_public(row)
            if not include_open and pub["is_open"]:
                continue
            sessions.append(pub)
        return {"sessions": sessions, "count": len(sessions)}

    def get_tour_session(self, session_id: str) -> dict[str, Any]:
        row = self._require_tour_session(session_id)
        data = self._session_public(row)
        availability = self.session_availability(session_id)
        data.update(availability)
        data["roster"] = self.session_roster(session_id)
        return data

    def session_roster(self, session_id: str) -> list[dict[str, Any]]:
        self._require_tour_session(session_id)
        rows = self._all(
            """
            SELECT b.booking_id, b.leader_name, b.contact, b.regular_count, b.wheelchair_count,
                   b.status AS booking_status, s.position
            FROM tour_booking_stops s
            JOIN tour_bookings b ON b.booking_id = s.booking_id
            WHERE s.session_id=? AND b.status=?
            ORDER BY s.position, b.booking_id
            """,
            (session_id, BOOKING_ACTIVE),
        )
        return rows

    # ------------------------------------------------------------- capacity
    def _active_bookings_on(self, session_id: str) -> list[dict[str, Any]]:
        return self._all(
            """
            SELECT b.booking_id, b.regular_count, b.wheelchair_count
            FROM tour_booking_stops s
            JOIN tour_bookings b ON b.booking_id = s.booking_id
            WHERE s.session_id=? AND b.status=?
            """,
            (session_id, BOOKING_ACTIVE),
        )

    def _pending_plan_rows(self) -> list[dict[str, Any]]:
        plans = self._all(
            "SELECT * FROM tour_swap_plans WHERE status=? ORDER BY created_at, plan_id",
            (PLAN_PENDING,),
        )
        for plan in plans:
            plan["groups"] = self._all(
                "SELECT * FROM tour_swap_plan_groups WHERE plan_id=? ORDER BY position, booking_id",
                (plan["plan_id"],),
            )
        return plans

    def _protected_extra(self, exclude_plan_id: str | None = None) -> dict[str, dict[str, int]]:
        """Positive net seat delta per session reserved by pending plans."""
        extra: dict[str, dict[str, int]] = {}
        for plan in self._pending_plan_rows():
            if exclude_plan_id is not None and plan["plan_id"] == exclude_plan_id:
                continue
            delta = self._plan_delta(plan)
            for session_id, usage in delta.items():
                bucket = extra.setdefault(session_id, {"regular": 0, "wheelchair": 0})
                bucket["regular"] += max(0, usage["regular"])
                bucket["wheelchair"] += max(0, usage["wheelchair"])
        return extra

    def _plan_delta(self, plan: dict[str, Any]) -> dict[str, dict[str, int]]:
        delta: dict[str, dict[str, int]] = {}

        def bump(session_id: str, reg: int, wch: int) -> None:
            bucket = delta.setdefault(session_id, {"regular": 0, "wheelchair": 0})
            bucket["regular"] += reg
            bucket["wheelchair"] += wch

        for group in plan["groups"]:
            booking = self._one(
                "SELECT regular_count, wheelchair_count FROM tour_bookings WHERE booking_id=?",
                (group["booking_id"],),
            )
            # Cancelled bookings no longer protect any seats.
            if booking is None:
                continue
            reg = int(booking["regular_count"])
            wch = int(booking["wheelchair_count"])
            for session_id in loads(group["original_route_json"], []):
                bump(session_id, -reg, -wch)
            for session_id in loads(group["selected_route_json"], []):
                bump(session_id, reg, wch)
        return delta

    def session_availability(self, session_id: str) -> dict[str, Any]:
        row = self._require_tour_session(session_id)
        committed = {"regular": 0, "wheelchair": 0}
        for booking in self._active_bookings_on(session_id):
            committed["regular"] += int(booking["regular_count"])
            committed["wheelchair"] += int(booking["wheelchair_count"])
        reserved = self._protected_extra().get(session_id, {"regular": 0, "wheelchair": 0})
        protected_regular = committed["regular"] + reserved["regular"]
        protected_wheelchair = committed["wheelchair"] + reserved["wheelchair"]
        return {
            "capacity_regular": int(row["capacity_regular"]),
            "capacity_wheelchair": int(row["capacity_wheelchair"]),
            "booked_regular": committed["regular"],
            "booked_wheelchair": committed["wheelchair"],
            "reserved_regular": reserved["regular"],
            "reserved_wheelchair": reserved["wheelchair"],
            "available_regular": int(row["capacity_regular"]) - protected_regular,
            "available_wheelchair": int(row["capacity_wheelchair"]) - protected_wheelchair,
        }

    # ------------------------------------------------------------- routes
    def _normalize_route(self, raw_route: Any) -> list[str]:
        if not isinstance(raw_route, list) or not raw_route:
            raise ApiError(400, "invalid_route", "线路必须是非空的场次 ID 列表")
        route: list[str] = []
        for item in raw_route:
            if isinstance(item, dict):
                session_id = item.get("session_id") or item.get("id")
            else:
                session_id = item
            if not session_id or not str(session_id).strip():
                raise ApiError(400, "invalid_route", "线路中存在空的场次 ID")
            route.append(str(session_id))
        if len(set(route)) != len(route):
            raise ApiError(400, "duplicate_session_in_route", "同一线路内场次不得重复")
        return route

    def _validate_route(
        self,
        route: list[str],
        regular: int,
        wheelchair: int,
        extra_reserved: dict[str, dict[str, int]] | None = None,
        check_capacity: bool = True,
    ) -> list[dict[str, Any]]:
        """Validate a concrete route: sessions exist, not open, non-overlapping,
        chronologically ordered, and (optionally) seats fit against protected
        usage.  Candidate lines of a swap plan skip the capacity check because
        the joint solver evaluates collective feasibility with the seats freed
        by the groups' own original routes."""
        stops: list[dict[str, Any]] = []
        now = self._parse(now_iso(), "now")
        previous_end: datetime | None = None
        structural: list[dict[str, Any]] = []
        for position, session_id in enumerate(route, start=1):
            row = self._require_tour_session(session_id)
            if self._is_open(row, now):
                raise ApiError(
                    409,
                    "tour_session_started",
                    f"场次已开场，不能再排入线路: {session_id}",
                    {"session_id": session_id, "effective_start_at": iso_time(self._effective_start(row, now))},
                )
            start = self._parse(row["planned_start_at"], "planned_start_at")
            end = self._parse(row["planned_end_at"], "planned_end_at")
            if previous_end is not None and start < previous_end:
                raise ApiError(
                    409,
                    "route_stops_overlap",
                    f"线路第 {position - 1} 站结束前第 {position} 站就开场，各站不能重叠",
                    {"previous_end_at": iso_time(previous_end), "next_start_at": iso_time(start)},
                )
            structural.append({
                "position": position,
                "session_id": session_id,
                "start_at": iso_time(start),
                "end_at": iso_time(end),
            })
            previous_end = end
        if not check_capacity:
            return structural
        # Capacity is checked only after the whole route's structure is valid,
        # so malformed lines report the structural error first.
        for stop in structural:
            session_id = stop["session_id"]
            availability = self.session_availability(session_id)
            reserved = (extra_reserved or {}).get(session_id, {"regular": 0, "wheelchair": 0})
            if availability["booked_regular"] + reserved["regular"] + regular > availability["capacity_regular"]:
                raise ApiError(
                    409,
                    "not_enough_regular_seats",
                    f"场次普通席不足: {session_id}",
                    {"session_id": session_id, "available": availability},
                )
            if availability["booked_wheelchair"] + reserved["wheelchair"] + wheelchair > availability["capacity_wheelchair"]:
                raise ApiError(
                    409,
                    "not_enough_wheelchair_seats",
                    f"场次轮椅位不足: {session_id}",
                    {"session_id": session_id, "available": availability},
                )
        return structural

    # ------------------------------------------------------------- bookings
    def create_booking(self, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        leader = body.get("leader_name") or body.get("leader")
        if not leader or not str(leader).strip():
            raise ApiError(400, "missing_leader_name", "领队姓名必填")
        regular = _require_int(body.get("regular_count", body.get("regular")), "regular_count")
        wheelchair = _require_int(body.get("wheelchair_count", body.get("wheelchair")), "wheelchair_count")
        if regular + wheelchair <= 0:
            raise ApiError(400, "invalid_demand", "普通席与轮椅位需求至少各填一个非零总数")
        route = self._normalize_route(body.get("route") or body.get("sessions"))

        idem = body.get("idempotency_key")
        if idem:
            existing = self._one(
                "SELECT booking_id FROM tour_bookings WHERE idempotency_key=?", (idem,)
            )
            if existing:
                return self.get_booking(existing["booking_id"]), False

        # Bookings are checked against all currently issued pending plans.
        reserved = self._protected_extra()
        stops = self._validate_route(route, regular, wheelchair, extra_reserved=reserved)

        booking_id = body.get("booking_id") or new_id("book")
        if self._one("SELECT booking_id FROM tour_bookings WHERE booking_id=?", (booking_id,)):
            raise ApiError(409, "booking_exists", f"报名号已存在: {booking_id}")
        timestamp = now_iso()

        def _write() -> None:
            self.db.conn.execute(
                "INSERT INTO tour_bookings(booking_id,leader_name,contact,regular_count,"
                "wheelchair_count,status,idempotency_key,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (booking_id, str(leader).strip(), body.get("contact"), regular, wheelchair,
                 BOOKING_ACTIVE, idem, timestamp, timestamp),
            )
            for stop in stops:
                self.db.conn.execute(
                    "INSERT INTO tour_booking_stops(stop_id,booking_id,session_id,position) VALUES(?,?,?,?)",
                    (new_id("stop"), booking_id, stop["session_id"], stop["position"]),
                )

        self._txn(_write)
        return self.get_booking(booking_id), True

    def _require_booking(self, booking_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM tour_bookings WHERE booking_id=?", (booking_id,))
        if row is None:
            raise ApiError(404, "booking_not_found", f"报名不存在: {booking_id}")
        return row

    def _booking_route(self, booking_id: str) -> list[dict[str, Any]]:
        rows = self._all(
            """
            SELECT s.position, s.session_id, t.planned_start_at, t.planned_end_at,
                   t.actual_start_at, t.title, t.venue
            FROM tour_booking_stops s
            JOIN tour_sessions t ON t.session_id = s.session_id
            WHERE s.booking_id=?
            ORDER BY s.position
            """,
            (booking_id,),
        )
        route = []
        for row in rows:
            route.append({
                "position": int(row["position"]),
                "session_id": row["session_id"],
                "title": row["title"],
                "venue": row["venue"],
                "start_at": row["planned_start_at"],
                "end_at": row["planned_end_at"],
                "effective_start_at": iso_time(self._effective_start(row)),
                "is_open": self._is_open(row),
            })
        return route

    def get_booking(self, booking_id: str) -> dict[str, Any]:
        row = self._require_booking(booking_id)
        data = dict(row)
        data["route"] = self._booking_route(booking_id)
        data["pending_plan_ids"] = [
            plan["plan_id"]
            for plan in self._pending_plan_rows()
            if any(g["booking_id"] == booking_id for g in plan["groups"])
        ]
        return data

    def list_bookings(self, status: str | None = None) -> dict[str, Any]:
        if status:
            rows = self._all(
                "SELECT * FROM tour_bookings WHERE status=? ORDER BY created_at, booking_id", (status,)
            )
        else:
            rows = self._all("SELECT * FROM tour_bookings ORDER BY created_at, booking_id")
        bookings = []
        for row in rows:
            item = dict(row)
            item["route"] = self._booking_route(row["booking_id"])
            bookings.append(item)
        return {"bookings": bookings, "count": len(bookings)}

    def cancel_booking(self, booking_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        row = self._require_booking(booking_id)
        if row["status"] != BOOKING_ACTIVE:
            return self.get_booking(booking_id)  # idempotent

        # A group whose original route has started can neither swap nor cancel.
        route = self._booking_route(booking_id)
        now = self._parse(now_iso(), "now")
        for stop in route:
            session_row = self._require_tour_session(stop["session_id"])
            if self._is_open(session_row, now):
                raise ApiError(
                    409,
                    "tour_session_started",
                    "原线路已有场次开场，不能退订",
                    {"session_id": stop["session_id"]},
                )

        # Offline verification ledger: any station with an unsettled gate
        # authorization or an actual release record cannot be removed from
        # the effective line by cancelling the whole registration.
        if self.admissions is not None:
            self.admissions.assert_stations_removable(
                booking_id, [stop["session_id"] for stop in route]
            )

        reason_note = body.get("reason")
        timestamp = now_iso()

        def _write() -> None:
            # Any pending plan involving this group dies with the registration.
            for plan in self._pending_plan_rows():
                if any(g["booking_id"] == booking_id for g in plan["groups"]):
                    self.db.conn.execute(
                        "UPDATE tour_swap_plans SET status=?, invalidate_reason=?, finalized_at=? "
                        "WHERE plan_id=? AND status=?",
                        (PLAN_INVALIDATED, "booking_cancelled", timestamp, plan["plan_id"], PLAN_PENDING),
                    )
            self.db.conn.execute(
                "DELETE FROM tour_booking_stops WHERE booking_id=?", (booking_id,)
            )
            self.db.conn.execute(
                "UPDATE tour_bookings SET status=?, updated_at=? WHERE booking_id=?",
                (BOOKING_CANCELLED, timestamp, booking_id),
            )
            # Unsubscribing the registration revokes every not-yet-picked
            # receiver reservation of this group in the same transaction.
            # Issued loans are untouched: devices still have to come back.
            if self.receivers is not None:
                self.receivers.cascade_cancel_for_booking(booking_id, timestamp)

        self._txn(_write)
        return self.get_booking(booking_id)

    # ------------------------------------------------------------- swap plans
    def create_swap_plan(self, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        raw_groups = body.get("groups")
        if not isinstance(raw_groups, list) or not raw_groups:
            raise ApiError(400, "missing_groups", "联合换场至少要包含一个已报名团体")
        deadline = self._parse(body.get("confirm_deadline") or body.get("deadline"), "confirm_deadline")
        now = self._parse(now_iso(), "now")
        if deadline <= now:
            raise ApiError(400, "invalid_deadline", "确认截止时间必须晚于当前时间")

        idem = body.get("idempotency_key")
        if idem:
            existing = self._one(
                "SELECT plan_id FROM tour_swap_plans WHERE idempotency_key=?", (idem,)
            )
            if existing:
                return self.get_swap_plan(existing["plan_id"]), False

        # 1. Load and validate every participating group and its candidate lines.
        seen_booking_ids: set[str] = set()
        groups: list[dict[str, Any]] = []
        for position, raw_group in enumerate(raw_groups, start=1):
            if not isinstance(raw_group, dict):
                raise ApiError(400, "invalid_group", "每个团体项必须是对象")
            booking_id = raw_group.get("booking_id")
            if not booking_id:
                raise ApiError(400, "missing_booking_id", f"第 {position} 个团体缺少 booking_id")
            booking_id = str(booking_id)
            if booking_id in seen_booking_ids:
                raise ApiError(400, "duplicate_booking_in_plan", f"团体在方案中重复: {booking_id}")
            seen_booking_ids.add(booking_id)
            booking = self._require_booking(booking_id)
            if booking["status"] != BOOKING_ACTIVE:
                raise ApiError(409, "booking_not_active", f"团体不是有效报名: {booking_id}")
            for plan in self._pending_plan_rows():
                if any(g["booking_id"] == booking_id for g in plan["groups"]):
                    raise ApiError(
                        409,
                        "group_already_in_pending_plan",
                        f"团体已参加待确认方案: {booking_id}",
                        {"plan_id": plan["plan_id"]},
                    )
            original_route = [stop["session_id"] for stop in self._booking_route(booking_id)]
            if not original_route:
                raise ApiError(409, "booking_not_active", f"团体当前没有生效线路: {booking_id}")
            # Original route must not have started.
            for session_id in original_route:
                session_row = self._require_tour_session(session_id)
                if self._is_open(session_row, now):
                    raise ApiError(
                        409,
                        "tour_session_started",
                        f"团体原线路已有场次开场，不能发起换场: {booking_id}",
                        {"session_id": session_id},
                    )
            raw_candidates = raw_group.get("candidates") or raw_group.get("candidate_routes")
            if not isinstance(raw_candidates, list) or not raw_candidates:
                raise ApiError(400, "missing_candidates", f"团体 {booking_id} 缺少候选新线路")
            # Stations carrying an unsettled authorization or any release
            # record are locked into the effective line: a candidate that
            # drops one is not a feasible swap choice (it is still stored and
            # shown with admission_allowed=false, preserving rank order).
            locked_stations = (
                self.admissions.locked_session_ids(booking_id)
                if self.admissions is not None else set()
            )
            candidates: list[dict[str, Any]] = []
            candidate_keys: set[tuple[str, ...]] = set()
            for rank, raw_candidate in enumerate(raw_candidates, start=1):
                route = self._normalize_route(raw_candidate.get("route") if isinstance(raw_candidate, dict)
                                              else raw_candidate)
                key = tuple(route)
                if key in candidate_keys:
                    raise ApiError(400, "duplicate_candidate", f"团体 {booking_id} 候选线路重复")
                candidate_keys.add(key)
                # Candidate lines must currently be bookable lines: unstarted,
                # non-overlapping stops in chronological order.  Joint seat
                # feasibility is decided by the optimisation below, which also
                # credits the seats freed on each group's original route.
                self._validate_route(
                    route,
                    int(booking["regular_count"]),
                    int(booking["wheelchair_count"]),
                    check_capacity=False,
                )
                dropped_locked = [
                    session_id for session_id in original_route
                    if session_id in locked_stations and session_id not in route
                ]
                candidates.append({
                    "rank": rank,
                    "route": route,
                    "admission_allowed": not dropped_locked,
                    "admission_dropped_locked_stations": dropped_locked,
                })
            groups.append({
                "position": position,
                "booking_id": booking_id,
                "booking": booking,
                "original_route": original_route,
                "candidates": candidates,
            })

        # 2. Optimisation: minimum total rank, tie broken lexicographically by
        #    booking id, comparing per-group ranks.
        selection = self._select_routes(groups)
        if selection is None:
            raise ApiError(
                409,
                "swap_no_solution",
                "所有候选组合都无法同时满足场次名额，办理失败，原票照常",
                {"booking_ids": sorted(seen_booking_ids)},
            )

        plan_id = new_id("swap")
        timestamp = now_iso()

        def _write() -> None:
            self.db.conn.execute(
                "INSERT INTO tour_swap_plans(plan_id,status,confirm_deadline,invalidate_reason,"
                "idempotency_key,created_at,finalized_at) VALUES(?,?,?,?,?,?,?)",
                (plan_id, PLAN_PENDING, iso_time(deadline), None, idem, timestamp, None),
            )
            for group in groups:
                rank, selected_route = selection[group["booking_id"]]
                self.db.conn.execute(
                    "INSERT INTO tour_swap_plan_groups(group_row_id,plan_id,booking_id,position,"
                    "original_route_json,candidates_json,selected_rank,selected_route_json) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        new_id("spg"), plan_id, group["booking_id"], group["position"],
                        dumps(group["original_route"]), dumps(group["candidates"]),
                        rank, dumps(selected_route),
                    ),
                )

        self._txn(_write)
        return self.get_swap_plan(plan_id), True

    def _select_routes(
        self, groups: list[dict[str, Any]]
    ) -> dict[str, tuple[int, list[str]]] | None:
        """DFS over candidates in rank order.

        Groups are processed in booking-id lexicographic order so that, with
        branches explored by ascending rank and equal-sum branches pruned, the
        first complete feasible assignment is the required optimum.
        """
        ordered = sorted(groups, key=lambda g: g["booking_id"])
        # Baseline usage on every touched session comes from ALL active
        # bookings (including groups outside this plan), then the participating
        # groups' original routes are removed because the swap frees them.
        committed: dict[str, dict[str, int]] = {}
        touched: set[str] = set()
        for group in ordered:
            touched.update(group["original_route"])
            for candidate in group["candidates"]:
                touched.update(candidate["route"])
        for session_id in touched:
            for booking in self._active_bookings_on(session_id):
                bucket = committed.setdefault(session_id, {"regular": 0, "wheelchair": 0})
                bucket["regular"] += int(booking["regular_count"])
                bucket["wheelchair"] += int(booking["wheelchair_count"])
        for group in ordered:
            booking = group["booking"]
            for session_id in group["original_route"]:
                bucket = committed.setdefault(session_id, {"regular": 0, "wheelchair": 0})
                bucket["regular"] -= int(booking["regular_count"])
                bucket["wheelchair"] -= int(booking["wheelchair_count"])
        # Reservations imposed by all other pending plans.
        external = self._protected_extra()

        capacities: dict[str, tuple[int, int]] = {}
        for session_id in touched:
            row = self._require_tour_session(session_id)
            capacities[session_id] = (int(row["capacity_regular"]), int(row["capacity_wheelchair"]))

        best: dict[str, Any] = {"sum": None, "assignment": None}
        current: dict[str, tuple[int, list[str]]] = {}
        delta = {sid: dict(usage) for sid, usage in committed.items()}

        def fits(session_id: str, reg: int, wch: int) -> bool:
            cap_reg, cap_wch = capacities[session_id]
            ext = external.get(session_id, {"regular": 0, "wheelchair": 0})
            bucket = delta.get(session_id, {"regular": 0, "wheelchair": 0})
            return bucket["regular"] + ext["regular"] + reg <= cap_reg and \
                bucket["wheelchair"] + ext["wheelchair"] + wch <= cap_wch

        def bump(route: list[str], reg: int, wch: int, sign: int) -> None:
            for session_id in route:
                bucket = delta.setdefault(session_id, {"regular": 0, "wheelchair": 0})
                bucket["regular"] += sign * reg
                bucket["wheelchair"] += sign * wch

        def backtrack(index: int, total: int) -> None:
            if best["sum"] is not None and total >= best["sum"]:
                return  # cannot improve; equal sums lose the lexicographic tie
            if index == len(ordered):
                best["sum"] = total
                best["assignment"] = dict(current)
                return
            group = ordered[index]
            booking = group["booking"]
            reg, wch = int(booking["regular_count"]), int(booking["wheelchair_count"])
            for candidate in group["candidates"]:
                if not candidate.get("admission_allowed", True):
                    continue  # drops a station with live verification ledger
                rank, route = candidate["rank"], candidate["route"]
                if all(fits(session_id, reg, wch) for session_id in route):
                    bump(route, reg, wch, +1)
                    current[group["booking_id"]] = (rank, route)
                    backtrack(index + 1, total + rank)
                    del current[group["booking_id"]]
                    bump(route, reg, wch, -1)
                    if best["assignment"] is not None:
                        return  # first feasible leaf is the optimum

        backtrack(0, 0)
        return best["assignment"]

    def _plan_group_public(self, plan_row: dict[str, Any], group: dict[str, Any]) -> dict[str, Any]:
        decision_row = self._one(
            "SELECT * FROM tour_swap_decisions WHERE plan_id=? AND booking_id=?",
            (plan_row["plan_id"], group["booking_id"]),
        )
        return {
            "booking_id": group["booking_id"],
            "position": int(group["position"]),
            "original_route": loads(group["original_route_json"], []),
            "candidates": loads(group["candidates_json"], []),
            "selected_rank": int(group["selected_rank"]),
            "selected_route": loads(group["selected_route_json"], []),
            "decision": decision_row["decision"] if decision_row else None,
            "decided_at": decision_row["decided_at"] if decision_row else None,
        }

    def get_swap_plan(self, plan_id: str) -> dict[str, Any]:
        plan_row = self._one("SELECT * FROM tour_swap_plans WHERE plan_id=?", (plan_id,))
        if plan_row is None:
            raise ApiError(404, "swap_plan_not_found", f"联合换场方案不存在: {plan_id}")
        group_rows = self._all(
            "SELECT * FROM tour_swap_plan_groups WHERE plan_id=? ORDER BY position, booking_id",
            (plan_id,),
        )
        groups = [self._plan_group_public(plan_row, g) for g in group_rows]
        decisions = [
            {
                "booking_id": g["booking_id"],
                "decision": g["decision"],
                "decided_at": g["decided_at"],
            }
            for g in groups
        ]
        accepted = [g["booking_id"] for g in groups if g["decision"] == DECISION_ACCEPT]
        rejected = [g["booking_id"] for g in groups if g["decision"] == DECISION_REJECT]
        return {
            "plan_id": plan_row["plan_id"],
            "status": plan_row["status"],
            "confirm_deadline": plan_row["confirm_deadline"],
            "invalidate_reason": plan_row["invalidate_reason"],
            "idempotency_key": plan_row["idempotency_key"],
            "created_at": plan_row["created_at"],
            "finalized_at": plan_row["finalized_at"],
            "groups": groups,
            "decisions": decisions,
            "accepted_booking_ids": accepted,
            "rejected_booking_ids": rejected,
            "all_accepted": len(accepted) == len(groups) and len(groups) > 0,
        }

    def list_swap_plans(self, status: str | None = None, booking_id: str | None = None) -> dict[str, Any]:
        if status:
            plans = self._all(
                "SELECT * FROM tour_swap_plans WHERE status=? ORDER BY created_at, plan_id", (status,)
            )
        else:
            plans = self._all("SELECT * FROM tour_swap_plans ORDER BY created_at, plan_id")
        result = []
        for plan in plans:
            detail = self.get_swap_plan(plan["plan_id"])
            if booking_id and not any(g["booking_id"] == booking_id for g in detail["groups"]):
                continue
            result.append(detail)
        return {"plans": result, "count": len(result)}

    # ------------------------------------------------------------- decisions
    def decide_swap_plan(
        self, plan_id: str, body: dict[str, Any], decision_override: str | None = None
    ) -> dict[str, Any]:
        plan_row = self._one("SELECT * FROM tour_swap_plans WHERE plan_id=?", (plan_id,))
        if plan_row is None:
            raise ApiError(404, "swap_plan_not_found", f"联合换场方案不存在: {plan_id}")
        booking_id = body.get("booking_id")
        if not booking_id:
            raise ApiError(400, "missing_booking_id", "决定必须携带报名号 booking_id")
        booking_id = str(booking_id)
        group_rows = self._all(
            "SELECT * FROM tour_swap_plan_groups WHERE plan_id=? ORDER BY position", (plan_id,)
        )
        if not any(g["booking_id"] == booking_id for g in group_rows):
            raise ApiError(404, "booking_not_in_plan", f"报名不属于该方案: {booking_id}")

        raw_decision = decision_override or body.get("decision") or body.get("choice")
        decision = DECISION_ALIASES.get(str(raw_decision).strip().lower() if raw_decision is not None else "")
        if decision is None:
            raise ApiError(400, "invalid_decision", "decision 必须是 accept(同意) 或 reject(拒绝)")

        # Repeated submission: a recorded decision is immutable and idempotent.
        existing = self._one(
            "SELECT * FROM tour_swap_decisions WHERE plan_id=? AND booking_id=?",
            (plan_id, booking_id),
        )
        if existing is not None:
            if existing["decision"] != decision:
                raise ApiError(
                    409,
                    "decision_locked",
                    "该团的决定已提交且不可更改",
                    {"recorded_decision": existing["decision"]},
                )
            return self.get_swap_plan(plan_id)

        # Lazy invalidation guard before accepting any new decision.
        self.sweep_pending_plans()
        plan_row = self._one("SELECT * FROM tour_swap_plans WHERE plan_id=?", (plan_id,))
        assert plan_row is not None
        if plan_row["status"] != PLAN_PENDING:
            raise ApiError(
                409,
                "plan_not_pending",
                f"方案已结束（{plan_row['status']}），不能再提交决定",
                {"status": plan_row["status"], "invalidate_reason": plan_row["invalidate_reason"]},
            )

        timestamp = now_iso()
        if decision == DECISION_REJECT:
            def _write() -> None:
                self.db.conn.execute(
                    "INSERT INTO tour_swap_decisions(decision_id,plan_id,booking_id,decision,decided_at) "
                    "VALUES(?,?,?,?,?)",
                    (new_id("dec"), plan_id, booking_id, DECISION_REJECT, timestamp),
                )
                self.db.conn.execute(
                    "UPDATE tour_swap_plans SET status=?, invalidate_reason=?, finalized_at=? "
                    "WHERE plan_id=?",
                    (PLAN_INVALIDATED, "rejected", timestamp, plan_id),
                )
            self._txn(_write)
            return self.get_swap_plan(plan_id)

        # accept
        def _write() -> None:
            # Re-check inside the transaction: another request (or the sweeper)
            # may have invalidated the plan after the lazy sweep above.
            fresh = self.db.conn.execute(
                "SELECT status FROM tour_swap_plans WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if fresh is None or fresh["status"] != PLAN_PENDING:
                raise ApiError(
                    409,
                    "plan_not_pending",
                    "方案已结束，不能再提交决定",
                    {"status": fresh["status"] if fresh else None},
                )
            self.db.conn.execute(
                "INSERT INTO tour_swap_decisions(decision_id,plan_id,booking_id,decision,decided_at) "
                "VALUES(?,?,?,?,?)",
                (new_id("dec"), plan_id, booking_id, DECISION_ACCEPT, timestamp),
            )
            accepted_rows = self.db.conn.execute(
                "SELECT COUNT(*) AS n FROM tour_swap_decisions WHERE plan_id=? AND decision=?",
                (plan_id, DECISION_ACCEPT),
            ).fetchone()
            total = len(group_rows)
            if int(accepted_rows["n"]) == total:
                # Final defence against admission-ledger stations being
                # dropped (plan creation already filtered such candidates).
                if self.admissions is not None:
                    for group in group_rows:
                        self.admissions.assert_route_preserves_locks(
                            group["booking_id"], loads(group["selected_route_json"], [])
                        )
                # All groups agreed: swap every ticket in one transaction.
                for group in group_rows:
                    selected_route = loads(group["selected_route_json"], [])
                    self.db.conn.execute(
                        "DELETE FROM tour_booking_stops WHERE booking_id=?",
                        (group["booking_id"],),
                    )
                    for position, session_id in enumerate(selected_route, start=1):
                        self.db.conn.execute(
                            "INSERT INTO tour_booking_stops(stop_id,booking_id,session_id,position) "
                            "VALUES(?,?,?,?)",
                            (new_id("stop"), group["booking_id"], session_id, position),
                        )
                    self.db.conn.execute(
                        "UPDATE tour_bookings SET updated_at=? WHERE booking_id=?",
                        (timestamp, group["booking_id"]),
                    )
                self.db.conn.execute(
                    "UPDATE tour_swap_plans SET status=?, finalized_at=? WHERE plan_id=?",
                    (PLAN_SWAPPED, timestamp, plan_id),
                )

        self._txn(_write)
        return self.get_swap_plan(plan_id)

    # ------------------------------------------------------------- sweeper
    def sweep_pending_plans(self) -> list[str]:
        """Invalidate pending plans whose guarantees no longer hold.

        Triggers: deadline reached, any original or selected-route session
        opened (effective start = min(planned, actual)), or a participant
        booking no longer active.
        """
        now = self._parse(now_iso(), "now")
        invalidated: list[str] = []
        # Run the whole sweep in one explicit transaction.  When invoked inside
        # an outer use-case transaction (decision/cancel), a savepoint keeps the
        # outer atomicity instead of committing independently.
        def _sweep() -> None:
            for plan in self._pending_plan_rows():
                reason: str | None = None
                deadline = self._parse(plan["confirm_deadline"], "confirm_deadline")
                if now >= deadline:
                    reason = "deadline_passed"
                if reason is None:
                    for group in plan["groups"]:
                        booking = self._one(
                            "SELECT status FROM tour_bookings WHERE booking_id=?",
                            (group["booking_id"],),
                        )
                        if booking is None or booking["status"] != BOOKING_ACTIVE:
                            reason = "booking_cancelled"
                            break
                if reason is None:
                    for group in plan["groups"]:
                        for session_id in loads(group["original_route_json"], []):
                            row = self._one(
                                "SELECT * FROM tour_sessions WHERE session_id=?", (session_id,)
                            )
                            if row is None or self._is_open(row, now):
                                reason = "original_session_started"
                                break
                        if reason:
                            break
                if reason is None:
                    for group in plan["groups"]:
                        for session_id in loads(group["selected_route_json"], []):
                            row = self._one(
                                "SELECT * FROM tour_sessions WHERE session_id=?", (session_id,)
                            )
                            if row is None or self._is_open(row, now):
                                reason = "selected_session_started"
                                break
                        if reason:
                            break
                if reason:
                    timestamp = now_iso()
                    self.db.conn.execute(
                        "UPDATE tour_swap_plans SET status=?, invalidate_reason=?, finalized_at=? "
                        "WHERE plan_id=? AND status=?",
                        (PLAN_INVALIDATED, reason, timestamp, plan["plan_id"], PLAN_PENDING),
                    )
                    invalidated.append(plan["plan_id"])

        self._txn(_sweep)
        return invalidated
