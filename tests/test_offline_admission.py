"""End-to-end tests for offline gate admission / ticket verification.

Covers the center HTTP invariants (quota splitting, idempotency, conflict
detection, out-of-order seal/record reconciliation, settlement accounting,
cancel/swap locking, concurrency and restart) and the offline terminal
durable store / CLI / local HTTP entry.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from audioguide.gate_terminal import TerminalError, TerminalStore
from audioguide.http_api import create_server

ROOT = Path(__file__).resolve().parents[1]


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


class OfflineAdmissionHttpTest(unittest.TestCase):
    server = None
    thread = None
    tmp = None
    client: ApiClient

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tmp.name) / "offline-admission.db")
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
    def session(self, day: int, start_h: int, end_h: int,
                 regular: int = 20, wheelchair: int = 4) -> str:
        _, body = self.client.post("/api/tour/sessions", {
            "title": f"离线测试场 d{day} {start_h}",
            "planned_start_at": f"2030-03-{day:02d}T{start_h:02d}:00:00Z",
            "planned_end_at": f"2030-03-{day:02d}T{end_h:02d}:00:00Z",
            "capacity_regular": regular,
            "capacity_wheelchair": wheelchair,
        }, 201)
        return body["session_id"]

    def booking(self, booking_id: str, regular: int, wheelchair: int, route: list[str],
                idem: str | None = None) -> dict:
        body = {"booking_id": booking_id, "leader_name": booking_id,
                "regular_count": regular, "wheelchair_count": wheelchair, "route": route}
        if idem:
            body["idempotency_key"] = idem
        _, payload = self.client.post("/api/tour/bookings", body, 201)
        return payload

    def auth(self, booking_id: str, session_id: str, gate: str, terminal: str,
             qr: int, qw: int, idem: str, expected: int = 201) -> tuple[int, dict]:
        return self.client.post("/api/tour/admissions/authorizations", {
            "booking_id": booking_id, "session_id": session_id, "gate_id": gate,
            "terminal_id": terminal, "regular_quota": qr, "wheelchair_quota": qw,
            "idempotency_key": idem,
        }, expected)

    def summary(self, session_id: str) -> dict:
        _, payload = self.client.get(f"/api/tour/admissions/session-summary?session_id={session_id}")
        return payload

    def group_row(self, session_id: str, booking_id: str) -> dict:
        data = self.summary(session_id)
        matches = [g for g in data["groups"] if g["booking_id"] == booking_id]
        self.assertEqual(1, len(matches), f"group {booking_id} not in summary of {session_id}")
        return matches[0]

    def record(self, release_id: str, auth_id: str, booking_id: str, session_id: str,
               gate: str, terminal: str, regular: int, wheelchair: int,
               request_id: str | None = None) -> dict:
        return {
            "release_id": release_id, "auth_id": auth_id, "booking_id": booking_id,
            "session_id": session_id, "gate_id": gate, "terminal_id": terminal,
            "request_id": request_id or f"req-{release_id}",
            "regular_count": regular, "wheelchair_count": wheelchair,
            "occurred_at": "2030-03-20T09:05:00Z", "created_at": "2030-03-20T09:05:01Z",
        }

    def upload_records(self, terminal: str, records: list[dict], expected: int = 200):
        return self.client.post(f"/api/tour/terminals/{terminal}/records",
                                {"terminal_id": terminal, "records": records}, expected)

    def upload_seal(self, terminal: str, seal: dict, expected: int = 200):
        return self.client.post(f"/api/tour/terminals/{terminal}/seals", seal, expected)

    def seal_for(self, seal_id: str, auth_id: str, terminal: str, gate: str,
                 release_ids: list[str], regular_total: int, wheelchair_total: int,
                 sealed_at: str = "2030-03-20T10:00:00Z") -> dict:
        return {
            "seal_id": seal_id, "auth_id": auth_id, "terminal_id": terminal, "gate_id": gate,
            "sealed_at": sealed_at, "release_ids": release_ids,
            "regular_total": regular_total, "wheelchair_total": wheelchair_total,
        }

    # ------------------------------------------------------------- allocation
    def test_01_split_allocation_idempotency_and_accounting_identity(self) -> None:
        c = self.client
        s = self.session(20, 9, 10)
        self.booking("book_off_a", 8, 2, [s], idem="book-off-a")

        st, a1 = self.auth("book_off_a", s, "gate_g1", "term_t1", 5, 1, "auth-01")
        self.assertEqual(201, st)
        a1_id = a1["auth_id"]
        # Same request re-sent -> original result.
        st, replay = self.auth("book_off_a", s, "gate_g1", "term_t1", 5, 1, "auth-01", expected=200)
        self.assertEqual(a1_id, replay["auth_id"])
        # Same request number with changed content -> rejected.
        st, conflict = self.auth("book_off_a", s, "gate_g1", "term_t1", 6, 1, "auth-01", expected=409)
        self.assertEqual("idempotency_conflict", conflict["error"]["code"])

        # Second gate takes the remaining 3 regular / 1 wheelchair slice.
        st, a2 = self.auth("book_off_a", s, "gate_g2", "term_t2", 3, 1, "auth-02")
        self.assertEqual(201, st)

        g = self.group_row(s, "book_off_a")
        self.assertEqual(0, g["confirmed_regular"])
        self.assertEqual(0, g["confirmed_wheelchair"])
        self.assertEqual(8, g["offline_pending_regular"])
        self.assertEqual(2, g["offline_pending_wheelchair"])
        self.assertEqual(0, g["allocatable_regular"])
        self.assertEqual(0, g["allocatable_wheelchair"])
        # C + O + A == ticket for both seat types.
        self.assertEqual(8, g["confirmed_regular"] + g["offline_pending_regular"]
                         + g["allocatable_regular"])
        self.assertEqual(2, g["confirmed_wheelchair"] + g["offline_pending_wheelchair"]
                         + g["allocatable_wheelchair"])

        # No room left on either type: independent checks.
        st, err = self.auth("book_off_a", s, "gate_g3", "term_t3", 1, 0, "auth-03", expected=409)
        self.assertEqual("admission_quota_exceeded", err["error"]["code"])
        self.assertEqual(0, err["error"]["details"]["allocatable_regular"])
        st, err = self.auth("book_off_a", s, "gate_g4", "term_t4", 0, 1, "auth-04", expected=409)
        self.assertEqual("admission_quota_exceeded", err["error"]["code"])
        self.assertEqual(0, err["error"]["details"]["allocatable_wheelchair"])

        # Only stations on the effective route are allocatable.
        s2 = self.session(20, 10, 11)
        st, err = self.auth("book_off_a", s2, "gate_g5", "term_t5", 1, 0, "auth-05", expected=409)
        self.assertEqual("station_not_on_effective_route", err["error"]["code"])
        st, err = self.auth("book_missing", s, "g", "t", 1, 0, "auth-x", expected=404)
        self.assertEqual("booking_not_found", err["error"]["code"])
        st, err = self.auth("book_off_a", "tsess_missing", "g", "t", 1, 0, "auth-y", expected=404)
        self.assertEqual("tour_session_not_found", err["error"]["code"])
        st, err = c.post("/api/tour/admissions/authorizations",
                         {"booking_id": "book_off_a", "session_id": s,
                          "gate_id": "g", "terminal_id": "t"}, expected=400)
        self.assertEqual("invalid_count", err["error"]["code"])
        st, err = self.auth("book_off_a", s, "gate_g6", "term_t6", 0, 0, "auth-06", expected=400)
        self.assertEqual("invalid_quota", err["error"]["code"])

        # Admission slices never add to session capacity occupancy: the
        # booking's own counts remain the only booked occupancy.
        _, roster = c.get(f"/api/tour/sessions/{s}/roster")
        self.assertEqual(8, roster["booked_regular"])
        self.assertEqual(2, roster["booked_wheelchair"])
        self.assertEqual(12, roster["available_regular"])
        self.assertEqual(2, roster["available_wheelchair"])

    # ------------------------------------------------------------- ingest/settle
    def test_02_records_seal_ordering_conflicts_and_settlement(self) -> None:
        c = self.client
        s = self.session(21, 9, 10)
        self.booking("book_off_b", 8, 2, [s], idem="book-off-b")
        _, a1 = self.auth("book_off_b", s, "gate_b1", "term_b1", 5, 1, "auth-b1")
        aid = a1["auth_id"]

        r1 = self.record("rel_b1", aid, "book_off_b", s, "gate_b1", "term_b1", 2, 1, "req-b1")
        r2 = self.record("rel_b2", aid, "book_off_b", s, "gate_b1", "term_b1", 2, 0, "req-b2")
        r3 = self.record("rel_b3", aid, "book_off_b", s, "gate_b1", "term_b1", 1, 0, "req-b3")

        # Seal confirmation arrives BEFORE any record (out of order).
        seal = self.seal_for("seal_b1", aid, "term_b1", "gate_b1",
                             ["rel_b1", "rel_b2", "rel_b3"], 5, 1)
        _, resp = self.upload_seal("term_b1", seal)
        self.assertTrue(resp["settlement"]["settled"] is False)
        self.assertEqual("waiting_records", resp["settlement"]["reason"])
        self.assertEqual(["rel_b1", "rel_b2", "rel_b3"], resp["settlement"]["missing_release_ids"])
        _, auth_view = c.get(f"/api/tour/admissions/authorizations/{aid}")
        self.assertEqual("sealed", auth_view["status"])

        # First batch: two records.
        _, resp = self.upload_records("term_b1", [r1, r2])
        self.assertEqual(2, resp["accepted"])
        # Reconciliation runs but r3 is still missing -> not settled.
        self.assertEqual(1, len(resp["settlements"]))
        self.assertFalse(resp["settlements"][0]["settled"])
        self.assertEqual(["rel_b3"], resp["settlements"][0]["missing_release_ids"])
        _, auth_view = c.get(f"/api/tour/admissions/authorizations/{aid}")
        self.assertEqual(4, auth_view["released_regular"])
        self.assertEqual(1, auth_view["released_wheelchair"])
        self.assertEqual(["rel_b3"], auth_view["settlement"]["missing_release_ids"])

        g = self.group_row(s, "book_off_b")
        self.assertEqual((4, 1), (g["confirmed_regular"], g["confirmed_wheelchair"]))
        self.assertEqual((1, 0), (g["offline_pending_regular"], g["offline_pending_wheelchair"]))
        self.assertEqual((3, 1), (g["allocatable_regular"], g["allocatable_wheelchair"]))

        # Duplicate re-send of an identical record is idempotent.
        _, resp = self.upload_records("term_b1", [dict(r1)])
        self.assertEqual(0, resp["accepted"])
        self.assertEqual(1, resp["duplicates"])
        self.assertEqual("duplicate", resp["results"][0]["status"])

        # Conflicting re-send with the same release_id but changed counts.
        bad = dict(r1)
        bad["regular_count"] = 3
        st, err = self.upload_records("term_b1", [bad], expected=409)
        self.assertEqual("admission_record_conflict", err["error"]["code"])
        self.assertEqual("rel_b1", err["error"]["details"]["release_id"])
        _, auth_view = c.get(f"/api/tour/admissions/authorizations/{aid}")
        self.assertEqual(4, auth_view["released_regular"])  # original preserved

        # Same request id reused for a different release -> conflict.
        bad_req = dict(r1)
        bad_req["release_id"] = "rel_bx"
        bad_req["request_id"] = "req-b1"
        st, err = self.upload_records("term_b1", [bad_req], expected=409)
        self.assertEqual("admission_request_conflict", err["error"]["code"])

        # Conflicting seal manifest for the same authorization.
        bad_seal = self.seal_for("seal_b1_other", aid, "term_b1", "gate_b1",
                                 ["rel_b1", "rel_b2"], 4, 1)
        st, err = self.upload_seal("term_b1", bad_seal, expected=409)
        self.assertEqual("seal_conflict", err["error"]["code"])
        # Identical seal re-send is idempotent.
        _, replay_seal = self.upload_seal("term_b1", dict(seal))
        self.assertTrue(replay_seal["replayed"])

        # Last missing record arrives (the "missing upload" is补传): settle.
        _, resp = self.upload_records("term_b1", [r3])
        self.assertEqual(1, resp["accepted"])
        self.assertEqual(True, resp["settlements"][0]["settled"])
        self.assertEqual(5, resp["settlements"][0]["summary"]["confirmed_regular"])
        self.assertEqual(1, resp["settlements"][0]["summary"]["confirmed_wheelchair"])
        _, auth_view = c.get(f"/api/tour/admissions/authorizations/{aid}")
        self.assertEqual("settled", auth_view["status"])
        self.assertIsNotNone(auth_view["settled_at"])

        g = self.group_row(s, "book_off_b")
        self.assertEqual((5, 1), (g["confirmed_regular"], g["confirmed_wheelchair"]))
        self.assertEqual((0, 0), (g["offline_pending_regular"], g["offline_pending_wheelchair"]))
        self.assertEqual((3, 1), (g["allocatable_regular"], g["allocatable_wheelchair"]))

        # After settlement a brand-new record is rejected; a duplicate still
        # collapses to the original.
        late = self.record("rel_b4", aid, "book_off_b", s, "gate_b1", "term_b1", 1, 0, "req-b4")
        st, err = self.upload_records("term_b1", [late], expected=409)
        self.assertEqual("authorization_settled", err["error"]["code"])
        _, resp = self.upload_records("term_b1", [dict(r3)])
        self.assertEqual("duplicate", resp["results"][0]["status"])

        # Center-side quota enforcement on upload + atomic batch rollback.
        _, a2 = self.auth("book_off_b", s, "gate_b2", "term_b2", 3, 1, "auth-b2")
        aid2 = a2["auth_id"]
        over1 = self.record("rel_c1", aid2, "book_off_b", s, "gate_b2", "term_b2", 2, 0, "req-c1")
        over2 = self.record("rel_c2", aid2, "book_off_b", s, "gate_b2", "term_b2", 2, 0, "req-c2")
        st, err = self.upload_records("term_b2", [over1, over2], expected=409)
        self.assertEqual("auth_quota_exceeded", err["error"]["code"])
        _, a2_view = c.get(f"/api/tour/admissions/authorizations/{aid2}")
        self.assertEqual(0, a2_view["record_count"])  # whole batch rolled back

        # Terminal path mismatch is rejected.
        st, err = self.upload_records("term_other", [dict(r1, terminal_id="term_b1")], expected=409)
        self.assertEqual("terminal_auth_mismatch", err["error"]["code"])

    def test_02b_records_before_seal_settle_immediately(self) -> None:
        s = self.session(21, 11, 12)
        self.booking("book_off_b2", 2, 0, [s], idem="book-off-b2")
        _, a = self.auth("book_off_b2", s, "gate_x", "term_x", 2, 0, "auth-b2x")
        aid = a["auth_id"]
        r = self.record("rel_x1", aid, "book_off_b2", s, "gate_x", "term_x", 2, 0, "req-x1")
        self.upload_records("term_x", [r])
        seal = self.seal_for("seal_x1", aid, "term_x", "gate_x", ["rel_x1"], 2, 0)
        _, resp = self.upload_seal("term_x", seal)
        self.assertTrue(resp["settlement"]["settled"])

    # ------------------------------------------------------------- booking ops
    def test_03_cancel_and_swap_respect_admission_ledger(self) -> None:
        c = self.client
        a = self.session(22, 9, 10)
        b = self.session(22, 10, 11)
        cc = self.session(22, 11, 12)
        self.booking("book_off_c", 4, 1, [a, b], idem="book-off-c")
        _, la = self.auth("book_off_c", a, "gate_c1", "term_c1", 2, 0, "lc-a")

        # Cancel is blocked while an authorization is unsettled.
        st, err = c.post("/api/tour/bookings/book_off_c/cancel", {}, expected=409)
        self.assertEqual("admission_station_locked", err["error"]["code"])
        self.assertEqual([a], [d["session_id"] for d in err["error"]["details"]["blocked_stations"]])

        # Swap: rank-1 candidate drops locked station A -> filtered out; the
        # rank-2 candidate retaining A (and adding C) is selected.
        _, plan = c.post("/api/tour/swap-plans", {
            "idempotency_key": "swap-lc-1",
            "confirm_deadline": "2030-03-22T08:00:00Z",
            "groups": [{"booking_id": "book_off_c", "candidates": [
                {"route": [b, cc]}, {"route": [a, b, cc]}]}],
        }, 201)
        group = plan["groups"][0]
        self.assertEqual(2, group["selected_rank"])
        self.assertEqual([a, b, cc], group["selected_route"])
        self.assertFalse(group["candidates"][0]["admission_allowed"])
        self.assertEqual([a], group["candidates"][0]["admission_dropped_locked_stations"])
        self.assertTrue(group["candidates"][1]["admission_allowed"])
        plan_id = plan["plan_id"]

        # During pending confirmation only intersection {A,B} can get new auth.
        st, err = self.auth("book_off_c", cc, "gate_c9", "term_c9", 1, 0, "lc-c", expected=409)
        self.assertEqual("station_not_in_swap_intersection", err["error"]["code"])
        self.assertEqual([a, b], err["error"]["details"]["intersection"])
        st, lb = self.auth("book_off_c", b, "gate_c2", "term_c2", 1, 0, "lc-b")
        self.assertEqual(201, st)
        st, la2 = self.auth("book_off_c", a, "gate_c3", "term_c3", 2, 1, "lc-a2")
        self.assertEqual(201, st)

        # Cancel still blocked during the pending plan.
        st, err = c.post("/api/tour/bookings/book_off_c/cancel", {}, expected=409)
        self.assertEqual("admission_station_locked", err["error"]["code"])

        # All groups accept (single group): whole route switches atomically.
        _, final = c.post(f"/api/tour/swap-plans/{plan_id}/accept",
                          {"booking_id": "book_off_c"}, 200)
        self.assertEqual("swapped", final["status"])
        _, viewed = c.get("/api/tour/bookings/book_off_c")
        self.assertEqual([a, b, cc], [s["session_id"] for s in viewed["route"]])

        # The retained station's verification ledger keeps working.
        r = self.record("rel_ca1", la["auth_id"], "book_off_c", a, "gate_c1", "term_c1",
                         1, 0, "req-ca1")
        self.upload_records("term_c1", [r])
        # New station C can now be authorized.
        st, auth_c = self.auth("book_off_c", cc, "gate_c9", "term_c9", 1, 0, "lc-c2")
        self.assertEqual(201, st)

        ledger = c.get("/api/tour/admissions/bookings/book_off_c/ledger")[1]
        self.assertEqual(4, len(ledger["authorizations"]))
        self.assertEqual(1, ledger["record_count"])
        self.assertEqual([a, b, cc], [s["session_id"] for s in ledger["effective_route"]])

        # A swap whose every candidate drops a locked station has no solution.
        d = self.session(23, 9, 10)
        e = self.session(23, 10, 11)
        self.booking("book_off_d", 2, 0, [d], idem="book-off-d")
        self.auth("book_off_d", d, "gate_d1", "term_d1", 2, 0, "ld-a")
        st, err = c.post("/api/tour/swap-plans", {
            "idempotency_key": "swap-lc-2",
            "confirm_deadline": "2030-03-23T08:00:00Z",
            "groups": [{"booking_id": "book_off_d", "candidates": [{"route": [e]}]}],
        }, expected=409)
        self.assertEqual("swap_no_solution", err["error"]["code"])

        # A settled zero-use authorization no longer locks the station:
        # cancellation succeeds and the ledger is preserved.
        f = self.session(24, 9, 10)
        self.booking("book_off_e", 1, 0, [f], idem="book-off-e")
        _, lf = self.auth("book_off_e", f, "gate_e1", "term_e1", 1, 0, "le-a")
        seal = self.seal_for("seal_e0", lf["auth_id"], "term_e1", "gate_e1", [], 0, 0)
        _, resp = self.upload_seal("term_e1", seal)
        self.assertTrue(resp["settlement"]["settled"])
        c.post("/api/tour/bookings/book_off_e/cancel", {"reason": "测试退订"}, 200)
        ledger_e = c.get("/api/tour/admissions/bookings/book_off_e/ledger")[1]
        self.assertEqual("cancelled", ledger_e["booking"]["status"])
        self.assertEqual(1, len(ledger_e["authorizations"]))
        self.assertEqual("settled", ledger_e["authorizations"][0]["status"])

        # A settled authorization WITH actual arrivals still blocks removal.
        g = self.session(25, 9, 10)
        self.booking("book_off_f", 1, 0, [g], idem="book-off-f")
        _, lg = self.auth("book_off_f", g, "gate_f1", "term_f1", 1, 0, "lf-a")
        rg = self.record("rel_f1", lg["auth_id"], "book_off_f", g, "gate_f1", "term_f1",
                         1, 0, "req-f1")
        self.upload_records("term_f1", [rg])
        seal_g = self.seal_for("seal_f1", lg["auth_id"], "term_f1", "gate_f1",
                               ["rel_f1"], 1, 0)
        self.upload_seal("term_f1", seal_g)
        st, err = c.post("/api/tour/bookings/book_off_f/cancel", {}, expected=409)
        self.assertEqual("admission_station_locked", err["error"]["code"])

    # ------------------------------------------------------------- concurrency
    def test_04_concurrent_authorization_issuance_never_exceeds_quota(self) -> None:
        s = self.session(26, 9, 10, regular=30, wheelchair=4)
        self.booking("book_off_conc", 10, 0, [s], idem="book-off-conc")
        results: list[tuple[int, str]] = []
        lock = threading.Lock()

        def issue(i: int) -> None:
            status, payload = self.auth(
                "book_off_conc", s, f"gate_conc_{i}", f"term_conc_{i}",
                1, 0, f"conc-auth-{i}", expected=None)
            code = payload.get("error", {}).get("code", payload.get("auth_id", "ok"))
            with lock:
                results.append((status, code))

        threads = [threading.Thread(target=issue, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        created = [r for r in results if r[0] == 201]
        rejected = [r for r in results if r[0] == 409]
        self.assertEqual(10, len(created), results)
        self.assertEqual(10, len(rejected), results)
        self.assertTrue(all(code == "admission_quota_exceeded" for _, code in rejected))
        listing = self.client.get(
            f"/api/tour/admissions/authorizations?booking_id=book_off_conc&session_id={s}")[1]
        self.assertEqual(10, len(listing["authorizations"]))
        self.assertEqual(10, sum(a["regular_quota"] for a in listing["authorizations"]))
        g = self.group_row(s, "book_off_conc")
        self.assertEqual(10, g["encumbered_regular"])
        self.assertEqual(0, g["allocatable_regular"])

    # ------------------------------------------------------------- restart
    def test_05_center_restart_preserves_admission_state(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = str(Path(tmp.name) / "restart-adm.db")
            server = create_server("127.0.0.1", 0, db_path)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client = ApiClient(f"http://127.0.0.1:{server.server_address[1]}")
            try:
                _, sess = client.post("/api/tour/sessions", {
                    "title": "重启验票场", "planned_start_at": "2030-03-27T09:00:00Z",
                    "planned_end_at": "2030-03-27T10:00:00Z",
                    "capacity_regular": 10, "capacity_wheelchair": 2}, 201)
                s = sess["session_id"]
                client.post("/api/tour/bookings", {
                    "booking_id": "book_restart", "leader_name": "重启团",
                    "regular_count": 3, "wheelchair_count": 1, "route": [s]}, 201)
                _, auth = client.post("/api/tour/admissions/authorizations", {
                    "booking_id": "book_restart", "session_id": s, "gate_id": "g",
                    "terminal_id": "t", "regular_quota": 3, "wheelchair_quota": 1,
                    "idempotency_key": "restart-auth"}, 201)
                aid = auth["auth_id"]
                rec = {
                    "release_id": "rel_restart_1", "auth_id": aid, "booking_id": "book_restart",
                    "session_id": s, "gate_id": "g", "terminal_id": "t", "request_id": "req-r1",
                    "regular_count": 2, "wheelchair_count": 1,
                    "occurred_at": "2030-03-27T09:05:00Z", "created_at": "2030-03-27T09:05:01Z"}
                client.post("/api/tour/terminals/t/records",
                            {"terminal_id": "t", "records": [rec]}, 200)
                seal = {"seal_id": "seal_restart_1", "auth_id": aid, "terminal_id": "t",
                        "gate_id": "g", "sealed_at": "2030-03-27T10:00:00Z",
                        "release_ids": ["rel_restart_1"], "regular_total": 2,
                        "wheelchair_total": 1}
                client.post("/api/tour/terminals/t/seals", seal, 200)
            finally:
                server.shutdown()
                server.bookings.stop_sweeper()
                server.server_close()
                server.db.close()
                thread.join(timeout=5)

            # Reopen the same database file with a fresh center process wiring.
            server2 = create_server("127.0.0.1", 0, db_path)
            thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
            thread2.start()
            try:
                client2 = ApiClient(f"http://127.0.0.1:{server2.server_address[1]}")
                _, view = client2.get(f"/api/tour/admissions/authorizations/{aid}")
                self.assertEqual("settled", view["status"])
                self.assertEqual(2, view["released_regular"])
                self.assertEqual(1, view["released_wheelchair"])
                _, summary = client2.get(
                    f"/api/tour/admissions/session-summary?session_id={s}")
                g = [x for x in summary["groups"] if x["booking_id"] == "book_restart"][0]
                self.assertEqual((2, 1), (g["confirmed_regular"], g["confirmed_wheelchair"]))
                self.assertEqual((1, 0), (g["allocatable_regular"], g["allocatable_wheelchair"]))
            finally:
                server2.shutdown()
                server2.bookings.stop_sweeper()
                server2.server_close()
                server2.db.close()
                thread2.join(timeout=5)
        finally:
            tmp.cleanup()

    # ------------------------------------------------------------- CLI entry
    def test_06_terminal_cli_subprocess_full_offline_then_sync(self) -> None:
        c = self.client
        s = self.session(28, 9, 10)
        self.booking("book_off_cli", 6, 1, [s], idem="book-off-cli")
        _, auth = self.auth("book_off_cli", s, "gate_cli", "term_cli", 5, 1, "auth-cli")
        aid = auth["auth_id"]
        db_path = str(Path(self.tmp.name) / "cli-terminal.db")
        base = c.base
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")

        def run_cli(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "audioguide.gate_terminal", *args],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30)

        p = run_cli("init", "--db", db_path, "--terminal-id", "term_cli",
                    "--gate-id", "gate_cli", "--center", base)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertIn("term_cli", p.stdout)

        p = run_cli("pull", "--db", db_path, "--center", base, "--terminal-id", "term_cli")
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertIn(aid, p.stdout)

        # Two batches registered while "offline" (these commands never dial).
        p = run_cli("checkin", "--db", db_path, "--auth-id", aid,
                    "--regular", "3", "--wheelchair", "1", "--request-id", "cli-req-1")
        self.assertEqual(0, p.returncode, p.stderr + p.stdout)
        first = json.loads(p.stdout)
        self.assertTrue(first["ok"])
        self.assertEqual({"regular": 2, "wheelchair": 0}, first["remaining"])
        release1 = first["release"]["release_id"]

        p = run_cli("checkin", "--db", db_path, "--auth-id", aid,
                    "--regular", "2", "--request-id", "cli-req-2")
        self.assertEqual(0, p.returncode, p.stderr + p.stdout)
        second = json.loads(p.stdout)
        self.assertEqual({"regular": 0, "wheelchair": 0}, second["remaining"])

        # New process = terminal restart: records still there.
        p = run_cli("status", "--db", db_path)
        self.assertEqual(0, p.returncode, p.stderr)
        dash = json.loads(p.stdout)
        row = [a for a in dash["auths"] if a["auth_id"] == aid][0]
        self.assertEqual(5, row["used_regular"])
        self.assertEqual(1, row["used_wheelchair"])
        self.assertEqual(2, dash["pending_upload_records"])

        # Over-quota is rejected locally with the stable code.
        p = run_cli("checkin", "--db", db_path, "--auth-id", aid,
                    "--regular", "1", "--request-id", "cli-req-over")
        self.assertNotEqual(0, p.returncode)
        self.assertEqual("terminal_quota_exceeded", json.loads(p.stdout)["error"]["code"])

        # Same request re-sent returns the original release.
        p = run_cli("checkin", "--db", db_path, "--auth-id", aid,
                    "--regular", "3", "--wheelchair", "1", "--request-id", "cli-req-1")
        self.assertEqual(0, p.returncode, p.stdout)
        replay = json.loads(p.stdout)
        self.assertTrue(replay["replayed"])
        self.assertEqual(release1, replay["release"]["release_id"])

        # Seal offline, then upload seal before records (ordering).
        p = run_cli("seal", "--db", db_path, "--auth-id", aid)
        self.assertEqual(0, p.returncode, p.stderr)
        seal_id = json.loads(p.stdout)["seal"]["seal_id"]
        p = run_cli("push-seal", "--db", db_path, "--center", base,
                    "--terminal-id", "term_cli", "--auth-id", aid)
        self.assertEqual(0, p.returncode, p.stderr + p.stdout)
        self.assertFalse(json.loads(p.stdout)["response"]["settlement"]["settled"])

        # Batch upload of the two records completes settlement.
        p = run_cli("push-records", "--db", db_path, "--center", base,
                    "--terminal-id", "term_cli", "--batch-size", "10")
        self.assertEqual(0, p.returncode, p.stderr + p.stdout)
        report = json.loads(p.stdout)
        self.assertEqual(2, report["records_sent"])

        _, view = c.get(f"/api/tour/admissions/authorizations/{aid}")
        self.assertEqual("settled", view["status"])
        self.assertEqual(5, view["released_regular"])
        self.assertEqual(1, view["released_wheelchair"])
        g = self.group_row(s, "book_off_cli")
        self.assertEqual((5, 1), (g["confirmed_regular"], g["confirmed_wheelchair"]))
        self.assertEqual((1, 0), (g["allocatable_regular"], g["allocatable_wheelchair"]))
        # Seal id was minted by the terminal and accepted by the center.
        self.assertEqual(seal_id, view["seal"]["seal_id"])

    def test_07_terminal_store_restart_and_serve_http(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = str(Path(tmp.name) / "term-store.db")
            bundle = {
                "auth_id": "auth_store_1", "booking_id": "book_store", "session_id": "tsess_store",
                "gate_id": "gate_store", "terminal_id": "term_store",
                "regular_quota": 2, "wheelchair_quota": 1, "status": "active",
            }
            store = TerminalStore(db_path)
            store.upsert_auth_bundle(bundle)
            r1 = store.checkin(auth_id="auth_store_1", booking_id=None, session_id=None,
                               regular=1, wheelchair=1, request_id="s-req-1", occurred_at=None)
            self.assertFalse(r1["replayed"])
            r2 = store.checkin(auth_id="auth_store_1", booking_id=None, session_id=None,
                               regular=1, wheelchair=0, request_id="s-req-2", occurred_at=None)
            self.assertEqual({"regular": 0, "wheelchair": 0}, r2["remaining"])
            # Idempotent replay and changed-content rejection.
            again = store.checkin(auth_id="auth_store_1", booking_id=None, session_id=None,
                                  regular=1, wheelchair=1, request_id="s-req-1", occurred_at=None)
            self.assertTrue(again["replayed"])
            self.assertEqual(r1["release"]["release_id"], again["release"]["release_id"])
            with self.assertRaises(TerminalError) as ctx:
                store.checkin(auth_id="auth_store_1", booking_id=None, session_id=None,
                              regular=2, wheelchair=0, request_id="s-req-1", occurred_at=None)
            self.assertEqual("terminal_request_conflict", ctx.exception.code)
            manifest = store.seal_auth("auth_store_1")
            self.assertEqual(2, len(manifest["release_ids"]))
            with self.assertRaises(TerminalError) as ctx2:
                store.checkin(auth_id="auth_store_1", booking_id=None, session_id=None,
                               regular=1, wheelchair=0, request_id="s-req-3", occurred_at=None)
            self.assertEqual("auth_sealed", ctx2.exception.code)
            store.close()

            # Reopen like a terminal restart: all state survives.
            store2 = TerminalStore(db_path)
            auths = store2.list_auths("auth_store_1")
            self.assertEqual(1, len(auths))
            self.assertTrue(bool(auths[0]["sealed"]))
            self.assertEqual(2, auths[0]["used_regular"])
            self.assertEqual(1, auths[0]["used_wheelchair"])
            self.assertEqual(2, len(store2.list_records("auth_store_1")))
            self.assertEqual(manifest["seal_id"], store2.seal_auth("auth_store_1")["seal_id"])

            # Optional local HTTP kiosk entry works offline.
            import argparse
            from audioguide.gate_terminal import TerminalApp
            args = argparse.Namespace(db=db_path, center=None, terminal_id=None, gate_id=None,
                                      host="127.0.0.1", port=0, batch_size=50, max_batches=None,
                                      auth_id="auth_store_1", all=False, pending=False,
                                      booking_id=None, session_id=None, regular=1, wheelchair=0,
                                      request_id=None, at=None)
            app = TerminalApp(args)
            server_thread = threading.Thread(target=app.cmd_serve, daemon=True)
            server_thread.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not hasattr(app, "_http_server"):
                time.sleep(0.02)
            port = app._http_server.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
                self.assertEqual(200, resp.status)
                self.assertTrue(json.loads(resp.read())["ok"])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=5) as resp:
                dash = json.loads(resp.read())
                self.assertEqual("auth_store_1", dash["auths"][0]["auth_id"])
            # POST /checkin on the sealed auth returns a structured 409.
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/checkin",
                data=json.dumps({"auth_id": "auth_store_1", "regular_count": 1}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                urllib.request.urlopen(req, timeout=5)
                self.fail("sealed checkin should fail")
            except urllib.error.HTTPError as exc:
                self.assertEqual(409, exc.code)
                self.assertEqual("auth_sealed", json.loads(exc.read())["error"]["code"])
            app._http_server.shutdown()
            server_thread.join(timeout=5)
            store2.close()
        finally:
            tmp.cleanup()


class TerminalSyncFailureTest(unittest.TestCase):
    def test_sync_against_dead_center_keeps_records_pending(self) -> None:
        import argparse
        from audioguide.gate_terminal import TerminalApp

        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = str(Path(tmp.name) / "term-offline.db")
            bundle = {
                "auth_id": "auth_off_1", "booking_id": "book_off", "session_id": "tsess_off",
                "gate_id": "gate_off", "terminal_id": "term_off",
                "regular_quota": 2, "wheelchair_quota": 0, "status": "active",
            }
            store = TerminalStore(db_path)
            store.upsert_auth_bundle(bundle)
            store.checkin(auth_id="auth_off_1", booking_id=None, session_id=None,
                          regular=1, wheelchair=0, request_id="off-req-1", occurred_at=None)
            store.seal_auth("auth_off_1")
            store.close()

            args = argparse.Namespace(
                db=db_path, center="http://127.0.0.1:1", terminal_id="term_off",
                gate_id="gate_off", batch_size=10, max_batches=None)
            app = TerminalApp(args)
            try:
                report = app.cmd_sync()
                self.assertFalse(report["ok"])
                self.assertEqual("center_unreachable", report["stages"]["records"]["error"])
            finally:
                app.store.close()

            # Nothing was marked synced: after the link returns, sync retries.
            reopened = TerminalStore(db_path)
            try:
                records = reopened.list_records()
                self.assertEqual(1, len(records))
                self.assertEqual("pending", records[0]["sync_state"])
                self.assertEqual(1, len(reopened.pending_seals()))
            finally:
                reopened.close()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
