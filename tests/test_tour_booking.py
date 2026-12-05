"""End-to-end tests for museum group bookings and joint swap plans."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from audioguide.http_api import create_server


class ApiClient:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None, expected: int | None = None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        payload = json.loads(raw.decode("utf-8")) if raw else None
        if expected is not None and status != expected:
            raise AssertionError(f"{method} {path}: expected {expected}, got {status}: {payload}")
        return status, payload

    def get(self, path: str, expected: int | None = 200):
        return self.call("GET", path, expected=expected)

    def post(self, path: str, body: dict, expected: int | None = 200):
        return self.call("POST", path, body=body, expected=expected)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TourBookingTest(unittest.TestCase):
    server = None
    thread = None
    tmp = None
    client: ApiClient

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tmp.name) / "test-tour.db")
        cls.server = create_server("127.0.0.1", 0, db_path)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        port = cls.server.server_address[1]
        cls.client = ApiClient(f"http://127.0.0.1:{port}")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.bookings.stop_sweeper()
        cls.server.server_close()
        cls.server.db.close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    # ------------------------------------------------------------- helpers
    def make_session(self, title: str, start_h: int, end_h: int,
                     regular: int = 10, wheelchair: int = 2,
                     day: int = 10) -> str:
        _, body = self.client.post("/api/tour/sessions", {
            "title": title,
            "planned_start_at": f"2030-03-{day:02d}T{start_h:02d}:00:00Z",
            "planned_end_at": f"2030-03-{day:02d}T{end_h:02d}:00:00Z",
            "capacity_regular": regular,
            "capacity_wheelchair": wheelchair,
        }, 201)
        return body["session_id"]

    def make_booking(self, leader: str, regular: int, wheelchair: int, route: list[str],
                     idem: str | None = None):
        body = {
            "leader_name": leader,
            "regular_count": regular,
            "wheelchair_count": wheelchair,
            "route": route,
        }
        if idem:
            body["idempotency_key"] = idem
        return self.client.call("POST", "/api/tour/bookings", body)

    def wait_for(self, plan_id: str, status: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, plan = self.client.get(f"/api/tour/swap-plans/{plan_id}")
            if plan["status"] == status:
                return plan
            time.sleep(0.05)
        raise AssertionError(f"plan {plan_id} did not reach {status}")

    # ------------------------------------------------------------- sessions & bookings
    def test_01_session_registration_booking_validation_and_roster(self) -> None:
        c = self.client
        a = self.make_session("陶瓷馆", 9, 10, regular=6, wheelchair=2)
        b = self.make_session("青铜馆", 10, 11, regular=6, wheelchair=2)
        # touch-end is allowed: previous stop may end exactly when next opens
        status, booking = self.make_booking("领队甲", 5, 1, [a, b], idem="book-01")
        self.assertEqual(201, status)
        booking_id = booking["booking_id"]
        self.assertEqual([a, b], [stop["session_id"] for stop in booking["route"]])

        # Idempotent re-submission returns the same registration.
        _, again = self.make_booking("领队甲", 5, 1, [a, b], idem="book-01")
        self.assertEqual(booking_id, again["booking_id"])

        # Roster and remaining capacity by seat type.
        _, roster = c.get(f"/api/tour/sessions/{a}/roster")
        self.assertEqual([booking_id], [row["booking_id"] for row in roster["roster"]])
        self.assertEqual(5, roster["booked_regular"])
        self.assertEqual(1, roster["booked_wheelchair"])
        self.assertEqual(1, roster["available_regular"])
        self.assertEqual(1, roster["available_wheelchair"])

        # Wheelchair seats run out independently of regular seats.
        st, err = self.make_booking("领队乙", 1, 2, [a])
        self.assertEqual(409, st)
        self.assertEqual("not_enough_wheelchair_seats", err["error"]["code"])

        # Remaining seats can still be booked.
        _, small = self.make_booking("领队丙", 1, 1, [a])
        _, roster2 = c.get(f"/api/tour/sessions/{a}/roster")
        self.assertEqual(2, len(roster2["roster"]))
        self.assertEqual(0, roster2["available_regular"])
        self.assertEqual(0, roster2["available_wheelchair"])

        # Unknown session, repeated session, overlapping stops, zero demand.
        st, err = self.make_booking("领队丁", 1, 0, ["tsess_does_not_exist"])
        self.assertEqual(404, st)
        st, err = self.make_booking("领队丁", 1, 0, [a, a])
        self.assertEqual(400, st)
        self.assertEqual("duplicate_session_in_route", err["error"]["code"])
        overlap = self.make_session("重叠场", 9, 10, regular=20, wheelchair=20)
        st, err = self.make_booking("领队丁", 1, 0, [a, overlap])
        self.assertEqual(409, st)
        self.assertEqual("route_stops_overlap", err["error"]["code"])
        st, err = self.make_booking("领队丁", 0, 0, [a])
        self.assertEqual(400, st)

        # Booking lookup by id returns the effective route.
        _, viewed = c.get(f"/api/tour/bookings/{booking_id}")
        self.assertEqual("active", viewed["status"])
        self.assertEqual([a, b], [stop["session_id"] for stop in viewed["route"]])

        # Cancellation releases the seats and removes the group from rosters.
        c.post(f"/api/tour/bookings/{small['booking_id']}/cancel", {}, 200)
        _, roster3 = c.get(f"/api/tour/sessions/{a}/roster")
        self.assertEqual([booking_id], [row["booking_id"] for row in roster3["roster"]])
        self.assertEqual(1, roster3["available_regular"])
        self.assertEqual(1, roster3["available_wheelchair"])
        # Repeated cancellation stays idempotent.
        c.post(f"/api/tour/bookings/{small['booking_id']}/cancel", {}, 200)

    def test_02_started_sessions_cannot_be_booked_swapped_or_cancelled(self) -> None:
        c = self.client
        a = self.make_session("古籍馆", 9, 10, regular=4, wheelchair=1, day=11)
        b = self.make_session("善本馆", 10, 11, regular=4, wheelchair=1, day=11)
        _, booking = self.make_booking("领队戊", 2, 1, [a, b])
        booking_id = booking["booking_id"]

        # Mark the first session as actually started (effective start moves to
        # the recorded actual opening, which is already in the past).
        past_start = iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        c.post(f"/api/tour/sessions/{a}/start", {"actual_start_at": past_start}, 200)
        _, detail = c.get(f"/api/tour/sessions/{a}")
        self.assertTrue(detail["is_open"])
        self.assertEqual(past_start, detail["effective_start_at"])

        st, err = self.make_booking("领队己", 1, 0, [a])
        self.assertEqual(409, st)
        self.assertEqual("tour_session_started", err["error"]["code"])
        st, err = c.post(f"/api/tour/bookings/{booking_id}/cancel", {}, expected=409)
        self.assertEqual("tour_session_started", err["error"]["code"])
        st, err = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-11T12:00:00Z",
            "groups": [{"booking_id": booking_id, "candidates": [{"route": [b]}]}],
        }, expected=409)
        self.assertEqual("tour_session_started", err["error"]["code"])

        # Starting twice is idempotent.
        c.post(f"/api/tour/sessions/{a}/start", {}, 200)

    # ------------------------------------------------------------- swap plans
    def test_03_joint_swap_optimal_ranks_tie_break_and_atomic_apply(self) -> None:
        c = self.client
        a = self.make_session("馆A", 9, 10, regular=10, wheelchair=2, day=12)
        b = self.make_session("馆B", 10, 11, regular=10, wheelchair=2, day=12)
        d = self.make_session("馆D", 9, 10, regular=10, wheelchair=2, day=12)
        e = self.make_session("馆E", 10, 11, regular=10, wheelchair=2, day=12)
        _, g1 = self.make_booking("团一", 8, 2, [a, b])
        _, g2 = self.make_booking("团二", 8, 2, [d, e])
        id1, id2 = g1["booking_id"], g2["booking_id"]

        # Each rank-1 line alone is impossible (targets are full by the other
        # group); a solution exists only by swapping both at once.
        _, plan = c.post("/api/tour/swap-plans", {
            "idempotency_key": "swap-opt-1",
            "confirm_deadline": "2030-03-12T08:00:00Z",
            "groups": [
                {"booking_id": id1, "candidates": [{"route": [d, e]}, {"route": [a, b]}]},
                {"booking_id": id2, "candidates": [{"route": [a, b]}, {"route": [d, e]}]},
            ],
        }, 201)
        plan_id = plan["plan_id"]
        selected = {g["booking_id"]: g["selected_rank"] for g in plan["groups"]}
        self.assertEqual({id1: 1, id2: 1}, selected)  # total rank 2 beats rank 4

        # While pending, original tickets remain on the rosters.
        _, roster = c.get(f"/api/tour/sessions/{a}/roster")
        self.assertEqual([id1], [row["booking_id"] for row in roster["roster"]])

        c.post(f"/api/tour/swap-plans/{plan_id}/accept", {"booking_id": id1}, 200)
        _, final = c.post(f"/api/tour/swap-plans/{plan_id}/accept", {"booking_id": id2}, 200)
        self.assertEqual("swapped", final["status"])
        self.assertTrue(final["all_accepted"])

        # Idempotent re-submission: one decision, same outcome.
        _, repeat = c.post(f"/api/tour/swap-plans/{plan_id}/accept", {"booking_id": id2}, 200)
        self.assertEqual("swapped", repeat["status"])
        self.assertEqual(1, len([d_ for d_ in repeat["decisions"] if d_["booking_id"] == id2]))
        st, err = c.post(f"/api/tour/swap-plans/{plan_id}/reject", {"booking_id": id2}, 409)
        self.assertEqual("decision_locked", err["error"]["code"])

        # New effective routes and rosters reflect the whole batch only.
        _, bk1 = c.get(f"/api/tour/bookings/{id1}")
        _, bk2 = c.get(f"/api/tour/bookings/{id2}")
        self.assertEqual([d, e], [s["session_id"] for s in bk1["route"]])
        self.assertEqual([a, b], [s["session_id"] for s in bk2["route"]])
        _, roster_a = c.get(f"/api/tour/sessions/{a}/roster")
        self.assertEqual([id2], [row["booking_id"] for row in roster_a["roster"]])
        _, roster_d = c.get(f"/api/tour/sessions/{d}/roster")
        self.assertEqual([id1], [row["booking_id"] for row in roster_d["roster"]])

        # Idempotent plan creation returns the same plan.
        _, same = c.post("/api/tour/swap-plans", {
            "idempotency_key": "swap-opt-1",
            "confirm_deadline": "2030-03-12T08:00:00Z",
            "groups": [
                {"booking_id": id1, "candidates": [{"route": [d, e]}, {"route": [a, b]}]},
                {"booking_id": id2, "candidates": [{"route": [a, b]}, {"route": [d, e]}]},
            ],
        })
        self.assertEqual(plan_id, same["plan_id"])

    def test_04_tie_break_uses_booking_id_lexicographic_order(self) -> None:
        c = self.client
        # Both groups want the same alternative session x.  A fixed holder
        # leaves room on x for exactly one group, so both rank-1 choices
        # together are impossible; the two feasible assignments are
        # (aaa=1, zzz=2) and (aaa=2, zzz=1), both with total rank 3.
        a = self.make_session(" 原线A", 9, 10, regular=20, wheelchair=5, day=13)
        b = self.make_session(" 原线B", 10, 11, regular=20, wheelchair=5, day=13)
        d = self.make_session(" 原线D", 9, 10, regular=20, wheelchair=5, day=13)
        e = self.make_session(" 原线E", 10, 11, regular=20, wheelchair=5, day=13)
        x = self.make_session(" 共同目标X", 9, 10, regular=7, wheelchair=5, day=13)
        self.make_booking("固定占座X", 4, 0, [x])  # 4 + one group(3) <= 7, + both > 7
        # Explicit booking ids guarantee a known lexicographic order.
        c.post("/api/tour/bookings", {
            "booking_id": "book_aaa", "leader_name": "X团", "regular_count": 3,
            "wheelchair_count": 1, "route": [a, b],
        }, 201)
        c.post("/api/tour/bookings", {
            "booking_id": "book_zzz", "leader_name": "Y团", "regular_count": 3,
            "wheelchair_count": 1, "route": [d, e],
        }, 201)
        _, plan = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-13T08:00:00Z",
            "groups": [
                {"booking_id": "book_aaa", "candidates": [{"route": [x]}, {"route": [a, b]}]},
                {"booking_id": "book_zzz", "candidates": [{"route": [x]}, {"route": [d, e]}]},
            ],
        }, 201)
        selected = {g["booking_id"]: g["selected_rank"] for g in plan["groups"]}
        self.assertEqual({"book_aaa": 1, "book_zzz": 2}, selected)

    def test_05_no_solution_keeps_original_tickets_valid(self) -> None:
        c = self.client
        a = self.make_session("满席A", 9, 10, regular=4, wheelchair=1, day=14)
        b = self.make_session("满席B", 10, 11, regular=4, wheelchair=1, day=14)
        d = self.make_session("满席D", 9, 10, regular=4, wheelchair=1, day=14)
        _, g1 = self.make_booking("满团一", 4, 1, [a])
        _, g2 = self.make_booking("满团二", 4, 1, [b])
        _, holder = self.make_booking("占座团", 4, 1, [d])
        st, err = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-14T08:00:00Z",
            "groups": [
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [d]}]},
            ],
        }, 409)
        self.assertEqual("swap_no_solution", err["error"]["code"])
        # No plan was created and the original tickets are untouched.
        _, listing = c.get("/api/tour/swap-plans")
        self.assertNotIn(err.get("details", {}).get("plan_id"), [p["plan_id"] for p in listing["plans"]])
        _, bk1 = c.get(f"/api/tour/bookings/{g1['booking_id']}")
        self.assertEqual([a], [s["session_id"] for s in bk1["route"]])
        _, roster_d = c.get(f"/api/tour/sessions/{d}/roster")
        self.assertEqual([holder["booking_id"]], [r["booking_id"] for r in roster_d["roster"]])

    def test_06_pending_plans_reserve_seats_but_spare_bookings_still_work(self) -> None:
        c = self.client
        a = self.make_session("预留A", 9, 10, regular=10, wheelchair=3, day=15)
        b = self.make_session("预留B", 10, 11, regular=10, wheelchair=3, day=15)
        d = self.make_session("预留D", 9, 10, regular=10, wheelchair=3, day=15)
        _, g1 = self.make_booking("预留团一", 6, 2, [a])
        _, g2 = self.make_booking("预留团二", 6, 2, [b])
        _, plan = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-15T08:00:00Z",
            "groups": [
                # g1 wants d (currently empty): plan reserves 6 regular + 2 wch on d
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d]}, {"route": [a]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [a]}, {"route": [b]}]},
            ],
        }, 201)
        self.assertEqual("pending", plan["status"])
        _, detail_d = c.get(f"/api/tour/sessions/{d}")
        self.assertEqual(6, detail_d["reserved_regular"])
        self.assertEqual(2, detail_d["reserved_wheelchair"])
        self.assertEqual(4, detail_d["available_regular"])
        self.assertEqual(1, detail_d["available_wheelchair"])
        # A booking fitting the remaining spare seats is accepted.
        status, spare = self.make_booking("余量团", 4, 1, [d])
        self.assertEqual(201, status)
        # One more regular seat would overcommit against the reservation.
        st, err = self.make_booking("超额团", 1, 0, [d])
        self.assertEqual(409, st)
        self.assertEqual("not_enough_regular_seats", err["error"]["code"])

        # A group can only belong to one pending plan at a time.
        st, err = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-15T08:30:00Z",
            "groups": [{"booking_id": g1["booking_id"], "candidates": [{"route": [b]}]}],
        }, 409)
        self.assertEqual("group_already_in_pending_plan", err["error"]["code"])

        # Two independent plans over the same sessions are allowed.
        _, other = self.make_booking("独立团", 1, 0, [b])
        _, plan2 = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-15T08:00:00Z",
            "groups": [{"booking_id": other["booking_id"], "candidates": [{"route": [a]}]}],
        }, 201)
        self.assertEqual("pending", plan2["status"])

    def test_07_rejection_cancellation_and_deadline_invalidate_plan(self) -> None:
        c = self.client
        a = self.make_session("失效A", 9, 10, regular=8, wheelchair=2, day=16)
        b = self.make_session("失效B", 10, 11, regular=8, wheelchair=2, day=16)
        d = self.make_session("失效D", 9, 10, regular=8, wheelchair=2, day=16)
        e = self.make_session("失效E", 10, 11, regular=8, wheelchair=2, day=16)
        _, g1 = self.make_booking("拒团一", 5, 1, [a, b])
        _, g2 = self.make_booking("拒团二", 5, 1, [d, e])

        # Rejection path
        _, plan = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-16T08:00:00Z",
            "groups": [
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d, e]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [a, b]}]},
            ],
        }, 201)
        _, rejected = c.post(f"/api/tour/swap-plans/{plan['plan_id']}/reject",
                             {"booking_id": g1["booking_id"]}, 200)
        self.assertEqual("invalidated", rejected["status"])
        self.assertEqual("rejected", rejected["invalidate_reason"])
        # Original tickets remain valid and on the roster.
        _, bk1 = c.get(f"/api/tour/bookings/{g1['booking_id']}")
        self.assertEqual([a, b], [s["session_id"] for s in bk1["route"]])
        # No further decisions on a dead plan.
        st, err = c.post(f"/api/tour/swap-plans/{plan['plan_id']}/accept",
                         {"booking_id": g2["booking_id"]}, 409)
        self.assertEqual("plan_not_pending", err["error"]["code"])

        # Cancellation path: cancelling a participant kills the pending plan.
        _, plan_b = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-16T08:00:00Z",
            "groups": [
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d, e]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [a, b]}]},
            ],
        }, 201)
        c.post(f"/api/tour/bookings/{g2['booking_id']}/cancel", {}, 200)
        dead = self.wait_for(plan_b["plan_id"], "invalidated")
        self.assertEqual("booking_cancelled", dead["invalidate_reason"])
        _, listing = c.get(f"/api/tour/swap-plans?booking_id={g2['booking_id']}")
        self.assertTrue(all(p["status"] != "pending" for p in listing["plans"]))

        # Deadline path: a near-future deadline is swept automatically.
        _, g3 = self.make_booking("时限团", 1, 0, [a])
        deadline = iso(datetime.now(timezone.utc) + timedelta(seconds=1))
        _, plan_c = c.post("/api/tour/swap-plans", {
            "confirm_deadline": deadline,
            "groups": [{"booking_id": g3["booking_id"], "candidates": [{"route": [b]}]}],
        }, 201)
        dead_c = self.wait_for(plan_c["plan_id"], "invalidated")
        self.assertEqual("deadline_passed", dead_c["invalidate_reason"])
        # Original ticket is still usable after the plan lapses.
        _, bk3 = c.get(f"/api/tour/bookings/{g3['booking_id']}")
        self.assertEqual([a], [s["session_id"] for s in bk3["route"]])

    def test_08_session_opening_invalidates_pending_plan(self) -> None:
        c = self.client
        a = self.make_session("开场A", 14, 15, regular=6, wheelchair=2, day=17)
        b = self.make_session("开场B", 15, 16, regular=6, wheelchair=2, day=17)
        d = self.make_session("开场D", 14, 15, regular=6, wheelchair=2, day=17)
        _, g1 = self.make_booking("开场团一", 4, 1, [a, b])
        _, g2 = self.make_booking("开场团二", 4, 1, [d])
        _, plan = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-17T13:00:00Z",
            "groups": [
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [a]}]},
            ],
        }, 201)
        # Opening a session on an original route invalidates the plan.
        c.post(f"/api/tour/sessions/{a}/start", {"actual_start_at": iso(datetime.now(timezone.utc) - timedelta(seconds=1))}, 200)
        dead = self.wait_for(plan["plan_id"], "invalidated")
        self.assertEqual("original_session_started", dead["invalidate_reason"])

        # Selected-route opening is also a trigger.
        _, g3 = self.make_booking("选中团", 1, 0, [b])
        _, plan2 = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-17T13:00:00Z",
            "groups": [{"booking_id": g3["booking_id"], "candidates": [{"route": [d]}]}],
        }, 201)
        c.post(f"/api/tour/sessions/{d}/start", {"actual_start_at": iso(datetime.now(timezone.utc) - timedelta(seconds=1))}, 200)
        dead2 = self.wait_for(plan2["plan_id"], "invalidated")
        self.assertEqual("selected_session_started", dead2["invalidate_reason"])

    def test_09_concurrent_decisions_never_leave_a_partial_swap(self) -> None:
        c = self.client
        a = self.make_session("并发A", 9, 10, regular=12, wheelchair=2, day=18)
        b = self.make_session("并发B", 10, 11, regular=12, wheelchair=2, day=18)
        d = self.make_session("并发D", 9, 10, regular=12, wheelchair=2, day=18)
        e = self.make_session("并发E", 10, 11, regular=12, wheelchair=2, day=18)
        _, g1 = self.make_booking("并发团一", 8, 2, [a, b])
        _, g2 = self.make_booking("并发团二", 8, 2, [d, e])
        _, plan = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-18T08:00:00Z",
            "groups": [
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d, e]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [a, b]}]},
            ],
        }, 201)
        plan_id = plan["plan_id"]

        results: list[tuple[str, str]] = []

        def decide(booking_id: str) -> None:
            st, payload = c.post(f"/api/tour/swap-plans/{plan_id}/accept",
                                 {"booking_id": booking_id})
            results.append((booking_id, payload.get("status", payload.get("error", {}).get("code", "?"))))

        threads = [threading.Thread(target=decide, args=(g["booking_id"],))
                   for g in plan["groups"]]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        _, final = c.get(f"/api/tour/swap-plans/{plan_id}")
        self.assertEqual("swapped", final["status"])
        self.assertEqual(2, len(final["accepted_booking_ids"]))
        # Both rosters moved together; no mixed intermediate state is observable.
        _, roster_a = c.get(f"/api/tour/sessions/{a}/roster")
        _, roster_d = c.get(f"/api/tour/sessions/{d}/roster")
        self.assertEqual([g2["booking_id"]], [r["booking_id"] for r in roster_a["roster"]])
        self.assertEqual([g1["booking_id"]], [r["booking_id"] for r in roster_d["roster"]])

    def test_10_state_survives_restart_with_same_rules(self) -> None:
        c = self.client
        a = self.make_session("重启A", 9, 10, regular=10, wheelchair=2, day=19)
        b = self.make_session("重启B", 10, 11, regular=10, wheelchair=2, day=19)
        d = self.make_session("重启D", 9, 10, regular=10, wheelchair=2, day=19)
        e = self.make_session("重启E", 10, 11, regular=10, wheelchair=2, day=19)
        _, g1 = self.make_booking("重启团一", 6, 1, [a, b])
        _, g2 = self.make_booking("重启团二", 6, 1, [d, e])
        f = self.make_session("重启F", 9, 10, regular=10, wheelchair=2, day=19)
        g = self.make_session("重启G", 10, 11, regular=10, wheelchair=2, day=19)
        _, g3 = self.make_booking("重启团三", 4, 1, [f, g])
        # g3's independent plan moves onto the a/b line: after the exchange
        # plan frees g1's seats there, it fits and creates a visible positive
        # reservation while pending, proving reservations survive restart.
        _, plan3 = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-19T08:00:00Z",
            "groups": [
                {"booking_id": g3["booking_id"], "candidates": [{"route": [a, b]}]},
            ],
        }, 201)
        # A two-group swap: g1 accepts before the restart, g2's decision is
        # still outstanding, so the plan stays pending and its reservations
        # remain in force across the restart.
        _, plan = c.post("/api/tour/swap-plans", {
            "confirm_deadline": "2030-03-19T08:00:00Z",
            "groups": [
                {"booking_id": g1["booking_id"], "candidates": [{"route": [d, e]}, {"route": [a, b]}]},
                {"booking_id": g2["booking_id"], "candidates": [{"route": [a, b]}, {"route": [d, e]}]},
            ],
        }, 201)
        plan_id = plan["plan_id"]
        # g3's independent plan reserves 4 seats on a/b while still pending.
        _, detail_before = c.get(f"/api/tour/sessions/{a}")
        self.assertEqual(4, detail_before["reserved_regular"])
        c.post(f"/api/tour/swap-plans/{plan_id}/accept",
               {"booking_id": g1["booking_id"]}, 200)

        # Restart the HTTP service against the same database file.
        db_path = self.server.db.path
        self.server.shutdown()
        self.server.bookings.stop_sweeper()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.server = create_server("127.0.0.1", 0, db_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        self.client = ApiClient(f"http://127.0.0.1:{port}")

        # The pending plan, the recorded decision and reservations survived.
        _, reloaded = self.client.get(f"/api/tour/swap-plans/{plan_id}")
        self.assertEqual("pending", reloaded["status"])
        self.assertEqual([g1["booking_id"]], reloaded["accepted_booking_ids"])
        # g3's independent plan and its positive reservation survived too.
        _, reloaded3 = self.client.get(f"/api/tour/swap-plans/{plan3['plan_id']}")
        self.assertEqual("pending", reloaded3["status"])
        _, detail_a = self.client.get(f"/api/tour/sessions/{a}")
        self.assertEqual(4, detail_a["reserved_regular"])

        # The remaining group completes the batch swap after the restart.
        _, final = self.client.post(f"/api/tour/swap-plans/{plan_id}/accept",
                                    {"booking_id": g2["booking_id"]}, 200)
        self.assertEqual("swapped", final["status"])
        _, bk1 = self.client.get(f"/api/tour/bookings/{g1['booking_id']}")
        _, bk2 = self.client.get(f"/api/tour/bookings/{g2['booking_id']}")
        self.assertEqual([d, e], [s["session_id"] for s in bk1["route"]])
        self.assertEqual([a, b], [s["session_id"] for s in bk2["route"]])

        # Duplicate decisions still collapse to one decision and one outcome.
        _, idem = self.client.post(f"/api/tour/swap-plans/{plan_id}/accept",
                                   {"booking_id": g2["booking_id"]}, 200)
        self.assertEqual("swapped", idem["status"])
        self.assertEqual(1, len([d_ for d_ in idem["decisions"] if d_["booking_id"] == g2["booking_id"]]))
        st, err = self.client.post(f"/api/tour/swap-plans/{plan_id}/reject",
                                   {"booking_id": g2["booking_id"]}, 409)
        self.assertEqual("decision_locked", err["error"]["code"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
