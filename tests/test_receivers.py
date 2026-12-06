"""End-to-end tests for cross-desk hearing-receiver borrow / return.

Every test method gets its own temporary SQLite database and real HTTP
server (random port), so the global priority solver never sees scenarios
from other tests.  Simulated clocks are passed via ``now_at`` / ``?now=``
to exercise time-crossing rules deterministically; the concurrency test
uses windows relative to the real clock.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from audioguide.http_api import create_server


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Api:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, (json.loads(raw.decode("utf-8")) if raw else None)

    def get(self, path: str, expected: int = 200, now: str | None = None):
        if now:
            path += ("&" if "?" in path else "?") + "now=" + quote(now, safe="")
        status, payload = self.call("GET", path)
        assert status == expected, f"GET {path}: expected {expected}, got {status}: {payload}"
        return payload

    def post(self, path: str, body: dict, expected: int = 200, now: str | None = None):
        payload_body = dict(body)
        if now is not None:
            payload_body["now_at"] = now
        status, payload = self.call("POST", path, payload_body)
        assert status == expected, f"POST {path}: expected {expected}, got {status}: {payload}"
        return payload

    def post_raw(self, path: str, body: dict):
        return self.call("POST", path, body)


class ReceiverHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "receivers.db")
        self.server = create_server("127.0.0.1", 0, self.db_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = Api(f"http://127.0.0.1:{self.server.server_address[1]}")

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.bookings.stop_sweeper()
        self.server.server_close()
        self.server.db.close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    # ------------------------------------------------------------- helpers
    def make_group(self, key: str, *, day: int = 1, start_h: int = 9, end_h: int = 12,
                   booking_id: str | None = None) -> tuple[str, str]:
        session_id = f"tsess_rx_{key}"
        self.client.post("/api/tour/sessions", {
            "session_id": session_id,
            "title": f"接收机演示场次 {key}",
            "planned_start_at": f"2030-05-{day:02d}T{start_h:02d}:00:00Z",
            "planned_end_at": f"2030-05-{day:02d}T{end_h:02d}:00:00Z",
            "capacity_regular": 50,
            "capacity_wheelchair": 10,
        }, expected=201)
        bid = booking_id or f"book_rx_{key}"
        self.client.post("/api/tour/bookings", {
            "booking_id": bid, "leader_name": f"观览团 {key}",
            "regular_count": 1, "wheelchair_count": 0, "route": [session_id],
        }, expected=201)
        return session_id, bid

    def desk(self, did: str, name: str | None = None) -> None:
        self.client.post("/api/tour/receivers/desks",
                         {"desk_id": did, "name": name or did}, expected=201)

    def device(self, serial: str, features: list[str], desk: str) -> dict:
        return self.client.post("/api/tour/receivers/devices",
                                {"serial_no": serial, "features": features, "desk_id": desk},
                                expected=201)

    def reservation(self, rid: str, booking: str, features: list[str],
                   pickup: str, ret_desk: str, start: str, end: str,
                   now: str | None = None) -> dict:
        return self.client.post("/api/tour/receivers/reservations", {
            "reservation_id": rid, "booking_id": booking, "features": features,
            "pickup_desk_id": pickup, "return_desk_id": ret_desk,
            "start_at": start, "end_at": end,
        }, expected=201, now=now)

    def board_map(self, now: str) -> dict[str, dict]:
        board = self.client.get("/api/tour/receivers/board", now=now)
        return {r["reservation_id"]: r for r in board["reservations"]}, board

    def error_code(self, status_payload: tuple) -> str:
        status, payload = status_payload
        self.assertGreaterEqual(status, 400)
        return payload["error"]["code"]

    # ------------------------------------------------------------- 01 registry
    def test_01_desk_device_registration_validation_and_queries(self) -> None:
        c = self.client
        d1 = c.post("/api/tour/receivers/desks", {"desk_id": "desk_t1_e", "name": "T1东馆"}, 201)
        self.assertEqual("desk_t1_e", d1["desk_id"])
        # Re-registering the same desk is idempotent (200, same row).
        d1b = c.post("/api/tour/receivers/desks", {"desk_id": "desk_t1_e", "name": "T1东馆"}, 200)
        self.assertEqual(d1["desk_id"], d1b["desk_id"])

        dev = self.device("RX-T1-01", ["fm", "loop"], "desk_t1_e")
        self.assertEqual(["fm", "loop"], dev["features"])
        self.assertEqual("at_desk", dev["location"]["kind"])
        self.assertEqual("desk_t1_e", dev["location"]["desk_id"])

        # Duplicate serial is a conflict.
        st, err = c.post_raw("/api/tour/receivers/devices",
                              {"serial_no": "RX-T1-01", "features": ["fm"], "desk_id": "desk_t1_e"})
        self.assertEqual(409, st)
        self.assertEqual("receiver_device_exists", err["error"]["code"])

        # Bad feature payload / missing desk.
        st, err = c.post_raw("/api/tour/receivers/devices",
                             {"serial_no": "RX-T1-02", "features": ["fm", 7], "desk_id": "desk_t1_e"})
        self.assertEqual(400, st)
        self.assertEqual("invalid_features", err["error"]["code"])
        st, err = c.post_raw("/api/tour/receivers/devices",
                              {"serial_no": "RX-T1-02", "features": ["fm"]})
        self.assertEqual(400, st)
        self.assertEqual("missing_field", err["error"]["code"])

        # Filters.
        listing = c.get("/api/tour/receivers/devices?desk_id=desk_t1_e")
        self.assertEqual(["RX-T1-01"], [d["serial_no"] for d in listing["devices"]])
        loop = c.get("/api/tour/receivers/devices?feature=loop")
        self.assertEqual(["RX-T1-01"], [d["serial_no"] for d in loop["devices"]])
        bt = c.get("/api/tour/receivers/devices?feature=bluetooth")
        self.assertEqual([], bt["devices"])

        # Staff can record a device arriving / moving between desks while free.
        moved = c.post("/api/tour/receivers/devices/RX-T1-01/location",
                       {"desk_id": "desk_t1_w"}, 200)
        self.assertEqual("desk_t1_w", moved["desk_id"])
        self.assertEqual("desk_t1_w", moved["location"]["desk_id"])
        desks = c.get("/api/tour/receivers/desks")
        ids = {d["desk_id"] for d in desks["desks"]}
        self.assertIn("desk_t1_e", ids)
        self.assertIn("desk_t1_w", ids)

    # ------------------------------------------------------------- 02 booking binding
    def test_02_reservation_needs_valid_booking_and_one_device_meets_all_features(self) -> None:
        c = self.client
        _, bid = self.make_group("t2", day=2)
        self.desk("desk_t2_e")
        self.desk("desk_t2_w")

        # Unknown enrollment number -> 404.
        st, err = c.post_raw("/api/tour/receivers/reservations", {
            "reservation_id": "rsv_t2_x", "booking_id": "book_does_not_exist",
            "features": ["fm"], "pickup_desk_id": "desk_t2_e", "return_desk_id": "desk_t2_w",
            "start_at": "2030-05-02T09:00:00Z", "end_at": "2030-05-02T10:00:00Z"})
        self.assertEqual(404, st)
        self.assertEqual("booking_not_found", err["error"]["code"])

        now = "2030-05-02T08:30:00Z"
        r = self.reservation("rsv_t2_1", bid, ["fm", "loop"], "desk_t2_e", "desk_t2_w",
                             "2030-05-02T09:00:00Z", "2030-05-02T10:00:00Z", now=now)
        # No device at all yet -> 待协调 and no predicted flow.
        self.assertEqual("pending_coordination", r["arrangement"])
        self.assertIsNone(r["predicted_flow"])

        # Features split across two devices do NOT satisfy "same unit".
        self.device("RX-T2-FM", ["fm"], "desk_t2_e")
        self.device("RX-T2-LOOP", ["loop"], "desk_t2_e")
        r = c.get("/api/tour/receivers/reservations/rsv_t2_1", now=now)
        self.assertEqual("pending_coordination", r["arrangement"])

        # A single device supporting both features (arrival) flips it to 可安排.
        self.device("RX-T2-ALL", ["fm", "loop"], "desk_t2_e")
        r = c.get("/api/tour/receivers/reservations/rsv_t2_1", now=now)
        self.assertEqual("arrangeable", r["arrangement"])
        self.assertEqual("可安排", r["arrangement_text"])
        self.assertEqual("RX-T2-ALL", r["predicted_flow"]["serial_no"])

        # A cancelled registration cannot bind new reservations.
        _, bid2 = self.make_group("t2b", day=2, booking_id="book_rx_t2b")
        c.post("/api/tour/bookings/book_rx_t2b/cancel", {"reason": "行程变更"}, expected=200)
        st, err = c.post_raw("/api/tour/receivers/reservations", {
            "reservation_id": "rsv_t2_c", "booking_id": "book_rx_t2b",
            "features": [], "pickup_desk_id": "desk_t2_e", "return_desk_id": "desk_t2_w",
            "start_at": "2030-05-02T11:00:00Z", "end_at": "2030-05-02T12:00:00Z"})
        self.assertEqual(409, st)
        self.assertEqual("booking_not_active", err["error"]["code"])

    # ------------------------------------------------------------- 03 priority + chains
    def test_03_priority_greedy_cross_desk_chains_and_shortage(self) -> None:
        c = self.client
        self.desk("desk_t3_e", "T3东馆")
        self.desk("desk_t3_w", "T3西馆")
        self.device("RX-T3-E1", ["fm", "loop"], "desk_t3_e")
        self.device("RX-T3-E2", ["fm", "bluetooth"], "desk_t3_e")
        self.device("RX-T3-E3", ["fm"], "desk_t3_e")
        self.device("RX-T3-W1", ["fm", "loop", "bluetooth"], "desk_t3_w")
        for key in ("a", "b", "c", "d"):
            self.make_group(f"t3_{key}", day=3, booking_id=f"book_rx_t3_{key}")

        now = "2030-05-03T08:30:00Z"
        self.reservation("rsv_t3_r1", "book_rx_t3_a", ["fm", "loop"],
                         "desk_t3_e", "desk_t3_w",
                         "2030-05-03T09:00:00Z", "2030-05-03T10:00:00Z", now)
        self.reservation("rsv_t3_r2", "book_rx_t3_b", ["fm"],
                         "desk_t3_w", "desk_t3_e",
                         "2030-05-03T10:00:00Z", "2030-05-03T11:00:00Z", now)
        self.reservation("rsv_t3_r3", "book_rx_t3_c", ["fm", "bluetooth"],
                         "desk_t3_e", "desk_t3_w",
                         "2030-05-03T09:30:00Z", "2030-05-03T10:30:00Z", now)
        self.reservation("rsv_t3_r4", "book_rx_t3_d", ["loop"],
                         "desk_t3_e", "desk_t3_w",
                         "2030-05-03T09:00:00Z", "2030-05-03T10:30:00Z", now)

        m, board = self.board_map(now)
        self.assertEqual("arrangeable", m["rsv_t3_r1"]["arrangement"])
        self.assertEqual("arrangeable", m["rsv_t3_r2"]["arrangement"])
        self.assertEqual("arrangeable", m["rsv_t3_r3"]["arrangement"])
        # The earliest reservation R1 is the only East loop unit's first link;
        # R4 (later, overlapping window) cannot be saved -> 待协调.
        self.assertEqual("pending_coordination", m["rsv_t3_r4"]["arrangement"])
        self.assertIsNone(m["rsv_t3_r4"]["predicted_flow"])

        # R1 is forced onto RX-T3-E1; the predicted flow ends at West at 10:00.
        f1 = m["rsv_t3_r1"]["predicted_flow"]
        self.assertEqual("RX-T3-E1", f1["serial_no"])
        self.assertEqual("desk_t3_w", f1["return_desk_id"])
        self.assertEqual("2030-05-03T10:00:00Z", f1["return_at"])

        # R2 (West pickup 10:00) is chained onto the same device after R1's
        # agreed West return; canonical witness picks RX-T3-E1.
        f2 = m["rsv_t3_r2"]["predicted_flow"]
        self.assertEqual("RX-T3-E1", f2["serial_no"])
        self.assertEqual("predicted_reservation", f2["source"]["kind"])
        self.assertEqual("rsv_t3_r1", f2["source"]["reservation_id"])
        self.assertEqual("desk_t3_w", f2["pickup_desk_id"])

        # R3 uses the East bluetooth unit RX-T3-E2.
        self.assertEqual("RX-T3-E2", m["rsv_t3_r3"]["predicted_flow"]["serial_no"])

        # The board's device flow chains describe exactly the arrangeable set.
        chain_serials = {f["serial_no"]: [s["reservation_id"] for s in f["chain"]]
                         for f in board["predicted_flows"]}
        self.assertEqual(["rsv_t3_r1", "rsv_t3_r2"], chain_serials["RX-T3-E1"])
        self.assertEqual(["rsv_t3_r3"], chain_serials["RX-T3-E2"])

        # The pending filter accepts the Chinese label too (percent-encoded).
        pending = c.get("/api/tour/receivers/reservations?arrangement=pending_coordination", now=now)
        self.assertIn("rsv_t3_r4", [r["reservation_id"] for r in pending["reservations"]])
        cn_path = "/api/tour/receivers/reservations?arrangement=" + quote("可安排", safe="")
        status, arrangeable = c.call("GET", cn_path + "&now=" + quote(now, safe=""))
        self.assertEqual(200, status)
        ids = {r["reservation_id"] for r in arrangeable["reservations"]}
        self.assertIn("rsv_t3_r1", ids)
        self.assertNotIn("rsv_t3_r4", ids)

    # ------------------------------------------------------------- 04 scan + idempotency
    def test_04_scan_window_feature_desk_and_handover_idempotency(self) -> None:
        c = self.client
        self.make_group("t4", day=4, booking_id="book_rx_t4")
        self.desk("desk_t4_e")
        self.desk("desk_t4_w")
        self.device("RX-T4-1", ["fm", "loop"], "desk_t4_e")
        self.device("RX-T4-2", ["fm"], "desk_t4_w")
        self.device("RX-T4-3", ["fm", "loop"], "desk_t4_w")
        self.reservation("rsv_t4_1", "book_rx_t4", ["fm", "loop"],
                         "desk_t4_e", "desk_t4_w",
                         "2030-05-04T09:00:00Z", "2030-05-04T10:00:00Z",
                         now="2030-05-04T08:30:00Z")

        issue = lambda hno, serial, at: c.post_raw("/api/tour/receivers/issue", {
            "handover_no": hno, "reservation_id": "rsv_t4_1", "serial_no": serial,
            "now_at": at})

        # Before agreed start.
        st, err = issue("HO-T4-BEFORE", "RX-T4-1", "2030-05-04T08:59:00Z")
        self.assertEqual(409, st)
        self.assertEqual("outside_pickup_window", err["error"]["code"])
        self.assertEqual("before_start", err["error"]["details"]["phase"])

        # Feature mismatch is reported before desk mismatch.
        st, err = issue("HO-T4-FEAT", "RX-T4-2", "2030-05-04T09:00:00Z")
        self.assertEqual(409, st)
        self.assertEqual("device_feature_mismatch", err["error"]["code"])
        self.assertEqual(["loop"], err["error"]["details"]["missing_features"])

        # Feature-complete unit but physically at the West desk.
        st, err = issue("HO-T4-DESK", "RX-T4-3", "2030-05-04T09:00:00Z")
        self.assertEqual(409, st)
        self.assertEqual("device_not_at_pickup_desk", err["error"]["code"])
        self.assertEqual("desk_t4_w", err["error"]["details"]["device_desk_id"])

        # Happy scan.
        st, ho = issue("HO-T4-01", "RX-T4-1", "2030-05-04T09:00:00Z")
        self.assertEqual(201, st)
        self.assertEqual("open", ho["status"])
        self.assertEqual("2030-05-04T09:00:00Z", ho["issued_at"])
        self.assertEqual("book_rx_t4", ho["booking_id"])

        # Exact re-send of the same handover order returns the original result.
        st, replay = issue("HO-T4-01", "RX-T4-1", "2030-05-04T09:00:00Z")
        self.assertEqual(200, st)
        self.assertTrue(replay["replayed"])
        self.assertEqual(ho["loan_id"], replay["loan_id"])

        # Same order number, changed serial content -> conflict, original kept.
        st, conflict = issue("HO-T4-01", "RX-T4-3", "2030-05-04T09:00:00Z")
        self.assertEqual(409, st)
        self.assertEqual("handover_conflict", conflict["error"]["code"])
        original = c.get("/api/tour/receivers/handovers/HO-T4-01")
        self.assertEqual("RX-T4-1", original["serial_no"])

        # A second new order against the already-issued reservation is refused.
        st, err = issue("HO-T4-02", "RX-T4-1", "2030-05-04T09:05:00Z")
        self.assertEqual(409, st)
        self.assertEqual("reservation_already_issued", err["error"]["code"])

        # Device query distinguishes physical lending state.
        dev = c.get("/api/tour/receivers/devices/RX-T4-1")
        self.assertEqual("lent", dev["status"])
        self.assertEqual("with_borrower", dev["location"]["kind"])
        self.assertEqual("HO-T4-01", dev["location"]["handover_no"])
        self.assertEqual("rsv_t4_1", dev["location"]["reservation_id"])
        rsv = c.get("/api/tour/receivers/reservations/rsv_t4_1")
        self.assertEqual("issued", rsv["status"])
        self.assertEqual("HO-T4-01", rsv["handover_no"])

    # ------------------------------------------------------------- 05 safety
    def test_05_scan_safety_rejects_serial_that_breaks_other_arrangements(self) -> None:
        c = self.client
        self.make_group("t5c1", day=5, booking_id="book_rx_t5_c1")
        self.make_group("t5c2", day=5, booking_id="book_rx_t5_c2")
        self.desk("desk_t5_n")
        # Two units at the North desk: P is the only loop-capable one.
        self.device("RX-T5-P", ["fm", "loop"], "desk_t5_n")
        self.device("RX-T5-Q", ["fm"], "desk_t5_n")
        now = "2030-05-05T08:40:00Z"
        self.reservation("rsv_t5_c1", "book_rx_t5_c1", ["fm"],
                         "desk_t5_n", "desk_t5_n",
                         "2030-05-05T09:00:00Z", "2030-05-05T10:00:00Z", now)
        self.reservation("rsv_t5_c2", "book_rx_t5_c2", ["fm", "loop"],
                         "desk_t5_n", "desk_t5_n",
                         "2030-05-05T09:00:00Z", "2030-05-05T10:00:00Z", now)
        m, _ = self.board_map(now)
        self.assertTrue(m["rsv_t5_c1"]["is_arrangeable"])
        self.assertTrue(m["rsv_t5_c2"]["is_arrangeable"])
        # Global witness assigns the basic unit Q to C1 and loop unit P to C2.
        self.assertEqual("RX-T5-Q", m["rsv_t5_c1"]["predicted_flow"]["serial_no"])
        self.assertEqual("RX-T5-P", m["rsv_t5_c2"]["predicted_flow"]["serial_no"])

        # Scanning the loop unit P for the fm-only C1 would strand C2.
        st, err = c.post_raw("/api/tour/receivers/issue", {
            "handover_no": "HO-T5-BAD", "reservation_id": "rsv_t5_c1",
            "serial_no": "RX-T5-P", "now_at": "2030-05-05T09:00:00Z"})
        self.assertEqual(409, st)
        self.assertEqual("issue_would_break_arrangement", err["error"]["code"])
        details = err["error"]["details"]
        self.assertEqual(["rsv_t5_c2"], details["lost_reservation_ids"])

        # The rejected order must not have been recorded and P stays free.
        st, _ = c.call("GET", "/api/tour/receivers/handovers/HO-T5-BAD")
        self.assertEqual(404, st)
        p = c.get("/api/tour/receivers/devices/RX-T5-P")
        self.assertEqual("available", p["status"])
        self.assertEqual("at_desk", p["location"]["kind"])

        # Staff can scan the other compatible unit Q instead.
        ho1 = c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T5-OK1", "reservation_id": "rsv_t5_c1",
            "serial_no": "RX-T5-Q", "now_at": "2030-05-05T09:00:00Z"}, 201)
        self.assertEqual("open", ho1["status"])
        ho2 = c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T5-OK2", "reservation_id": "rsv_t5_c2",
            "serial_no": "RX-T5-P", "now_at": "2030-05-05T09:00:00Z"}, 201)
        self.assertEqual("RX-T5-P", ho2["serial_no"])
        opens = c.get("/api/tour/receivers/handovers?status=open")
        self.assertEqual({"HO-T5-OK1", "HO-T5-OK2"},
                         {h["handover_no"] for h in opens["handovers"]})

    # ------------------------------------------------------------- 06 returns
    def test_06_return_records_actual_desk_time_and_drives_reevaluation(self) -> None:
        c = self.client
        self.make_group("t6", day=6, booking_id="book_rx_t6")
        self.desk("desk_t6_e")
        self.desk("desk_t6_w")
        self.device("RX-T6-A", ["fm", "loop"], "desk_t6_e")
        self.device("RX-T6-B", ["fm"], "desk_t6_w")
        # R1: East loop pickup 09-10 -> West return.
        self.reservation("rsv_t6_r1", "book_rx_t6", ["fm", "loop"],
                         "desk_t6_e", "desk_t6_w",
                         "2030-05-06T09:00:00Z", "2030-05-06T10:00:00Z",
                         now="2030-05-06T08:30:00Z")
        # R2: West pickup 10-11 -> East return (chains R1's unit).
        self.reservation("rsv_t6_r2", "book_rx_t6", ["fm"],
                         "desk_t6_w", "desk_t6_e",
                         "2030-05-06T10:00:00Z", "2030-05-06T11:00:00Z",
                         now="2030-05-06T08:30:00Z")

        c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T6-1", "reservation_id": "rsv_t6_r1",
            "serial_no": "RX-T6-A", "now_at": "2030-05-06T09:00:00Z"}, 201)

        # Early return at the agreed West desk at 09:55.
        ret = c.post("/api/tour/receivers/handovers/HO-T6-1/return", {
            "desk_id": "desk_t6_w", "returned_at": "2030-05-06T09:55:00Z",
            "now_at": "2030-05-06T09:55:00Z"}, 200)
        self.assertEqual("returned", ret["status"])
        self.assertEqual("desk_t6_w", ret["actual_return_desk_id"])
        self.assertEqual("2030-05-06T09:55:00Z", ret["returned_at"])
        dev = c.get("/api/tour/receivers/devices/RX-T6-A")
        self.assertEqual("available", dev["status"])
        self.assertEqual("desk_t6_w", dev["location"]["desk_id"])
        self.assertEqual("2030-05-06T09:55:00Z", dev["location"]["since_at"])

        # At 10:00 R2 is due at West and can take the early-returned unit.
        r2 = c.get("/api/tour/receivers/reservations/rsv_t6_r2",
                    now="2030-05-06T10:00:00Z")
        self.assertEqual("arrangeable", r2["arrangement"])
        self.assertEqual("RX-T6-A", r2["predicted_flow"]["serial_no"])
        ho2 = c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T6-2", "reservation_id": "rsv_t6_r2",
            "serial_no": "RX-T6-A", "now_at": "2030-05-06T10:00:00Z"}, 201)

        # R5 (registered after the loans are out): East pickup 11-12 -> West
        # return; it is predicted to chain A from R2's agreed East return
        # at 11:00, so it starts as 可安排.
        r5_created = self.reservation("rsv_t6_r5", "book_rx_t6", ["fm"],
                                      "desk_t6_e", "desk_t6_w",
                                      "2030-05-06T11:00:00Z", "2030-05-06T12:00:00Z",
                                      now="2030-05-06T10:05:00Z")
        self.assertEqual("arrangeable", r5_created["arrangement"])
        self.assertEqual("RX-T6-A", r5_created["predicted_flow"]["serial_no"])
        r5_before = c.get("/api/tour/receivers/reservations/rsv_t6_r5",
                          now="2030-05-06T10:05:00Z")
        self.assertEqual("arrangeable", r5_before["arrangement"])
        self.assertEqual("RX-T6-A", r5_before["predicted_flow"]["serial_no"])

        # R2 is actually returned to the WEST pickup desk (not the agreed
        # East) at 10:40 -- a cross-desk early-ish return.  The record is
        # accepted unconditionally and R5 loses its chain -> 待协调.
        ret2 = c.post("/api/tour/receivers/returns", {
            "serial_no": "RX-T6-A", "desk_id": "desk_t6_w",
            "returned_at": "2030-05-06T10:40:00Z", "now_at": "2030-05-06T10:40:00Z"}, 200)
        self.assertEqual("HO-T6-2", ret2["handover_no"])
        self.assertEqual("desk_t6_w", ret2["actual_return_desk_id"])
        r5_after = c.get("/api/tour/receivers/reservations/rsv_t6_r5",
                         now="2030-05-06T10:41:00Z")
        self.assertEqual("pending_coordination", r5_after["arrangement"])
        self.assertIsNone(r5_after["predicted_flow"])

        # Returning the same handover again is idempotent; returning a serial
        # with no open loan is a conflict.
        again = c.post("/api/tour/receivers/handovers/HO-T6-2/return",
                       {"desk_id": "desk_t6_w"}, 200)
        self.assertTrue(again["replayed"])
        st, err = c.post_raw("/api/tour/receivers/returns",
                             {"serial_no": "RX-T6-A", "desk_id": "desk_t6_w"})
        self.assertEqual(409, st)
        self.assertEqual("no_open_loan_for_serial", err["error"]["code"])
        st, err = c.post_raw("/api/tour/receivers/returns",
                             {"serial_no": "RX-T6-GHOST", "desk_id": "desk_t6_e"})
        self.assertEqual(409, st)
        self.assertEqual("no_open_loan_for_serial", err["error"]["code"])

    # ------------------------------------------------------------- 07 cancel cascade
    def test_07_staff_cancel_and_booking_unsubscribe_cascade_keep_loans(self) -> None:
        c = self.client
        self.desk("desk_t7_e")
        self.desk("desk_t7_w")
        self.device("RX-T7-1", ["fm"], "desk_t7_e")
        self.make_group("t7staff", day=7, booking_id="book_rx_t7_staff")
        self.make_group("t7unsub", day=7, booking_id="book_rx_t7_unsub")

        # Staff cancels a not-yet-picked reservation.
        self.reservation("rsv_t7_s", "book_rx_t7_staff", ["fm"],
                         "desk_t7_e", "desk_t7_w",
                         "2030-05-07T09:00:00Z", "2030-05-07T10:00:00Z",
                         now="2030-05-07T08:30:00Z")
        canc = c.post("/api/tour/receivers/reservations/rsv_t7_s/cancel",
                      {"reason": "团临时改线"}, 200)
        self.assertEqual("cancelled", canc["status"])
        self.assertIn("staff_cancelled", canc["cancel_reason"])
        # Idempotent repeat.
        canc2 = c.post("/api/tour/receivers/reservations/rsv_t7_s/cancel", {}, 200)
        self.assertEqual("cancelled", canc2["status"])

        # The unsubscribing group has one issued loan and one still-booked rsv.
        self.reservation("rsv_t7_u1", "book_rx_t7_unsub", ["fm"],
                         "desk_t7_e", "desk_t7_w",
                         "2030-05-07T09:00:00Z", "2030-05-07T10:00:00Z",
                         now="2030-05-07T08:30:00Z")
        self.reservation("rsv_t7_u2", "book_rx_t7_unsub", [],
                         "desk_t7_e", "desk_t7_w",
                         "2030-05-07T10:00:00Z", "2030-05-07T11:00:00Z",
                         now="2030-05-07T08:30:00Z")
        c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T7-U1", "reservation_id": "rsv_t7_u1",
            "serial_no": "RX-T7-1", "now_at": "2030-05-07T09:00:00Z"}, 201)

        # A picked reservation cannot be staff-cancelled.
        st, err = c.post_raw("/api/tour/receivers/reservations/rsv_t7_u1/cancel", {})
        self.assertEqual(409, st)
        self.assertEqual("reservation_already_issued", err["error"]["code"])

        # The registration is unsubscribed through the existing tour API.
        c.post("/api/tour/bookings/book_rx_t7_unsub/cancel", {"reason": "报名退订"}, 200)
        booking = c.get("/api/tour/bookings/book_rx_t7_unsub")
        self.assertEqual("cancelled", booking["status"])

        # Its unpicked reservation is revoked by the cascade...
        u2 = c.get("/api/tour/receivers/reservations/rsv_t7_u2")
        self.assertEqual("cancelled", u2["status"])
        self.assertEqual("booking_cancelled", u2["cancel_reason"])
        # ...while the issued reservation and the open loan survive.
        u1 = c.get("/api/tour/receivers/reservations/rsv_t7_u1")
        self.assertEqual("issued", u1["status"])
        ho = c.get("/api/tour/receivers/handovers/HO-T7-U1")
        self.assertEqual("open", ho["status"])
        opens = c.get("/api/tour/receivers/handovers?status=open&booking_id=book_rx_t7_unsub")
        self.assertEqual(["HO-T7-U1"], [h["handover_no"] for h in opens["handovers"]])

        # The borrowed device can still be physically returned after unsubscribe.
        ret = c.post("/api/tour/receivers/handovers/HO-T7-U1/return", {
            "desk_id": "desk_t7_w", "returned_at": "2030-05-07T10:05:00Z",
            "now_at": "2030-05-07T10:05:00Z"}, 200)
        self.assertEqual("returned", ret["status"])
        u1b = c.get("/api/tour/receivers/reservations/rsv_t7_u1")
        self.assertEqual("returned", u1b["status"])

    # ------------------------------------------------------------- 08 expiry/overdue
    def test_08_expiry_at_end_and_overdue_lent_device_excluded(self) -> None:
        c = self.client
        self.make_group("t8", day=8, booking_id="book_rx_t8")
        self.desk("desk_t8_n")
        self.device("RX-T8-L", ["loop"], "desk_t8_n")
        self.device("RX-T8-B", ["fm"], "desk_t8_n")

        # Unpicked reservation whose window already ended -> expired lazily.
        self.reservation("rsv_t8_exp", "book_rx_t8", ["fm"],
                         "desk_t8_n", "desk_t8_n",
                         "2030-05-08T08:00:00Z", "2030-05-08T08:30:00Z",
                         now="2030-05-08T07:59:00Z")
        exp = c.get("/api/tour/receivers/reservations/rsv_t8_exp", now="2030-05-08T09:00:00Z")
        self.assertEqual("expired", exp["status"])
        self.assertIsNone(exp["arrangement"])
        st, err = c.post_raw("/api/tour/receivers/issue", {
            "handover_no": "HO-T8-EXP", "reservation_id": "rsv_t8_exp",
            "serial_no": "RX-T8-B", "now_at": "2030-05-08T09:00:00Z"})
        self.assertEqual(409, st)
        self.assertEqual("outside_pickup_window", err["error"]["code"])
        self.assertEqual("after_end", err["error"]["details"]["phase"])

        # O1 borrows the only loop unit 09:00-10:00.
        self.reservation("rsv_t8_o1", "book_rx_t8", ["loop"],
                         "desk_t8_n", "desk_t8_n",
                         "2030-05-08T09:00:00Z", "2030-05-08T10:00:00Z",
                         now="2030-05-08T08:30:00Z")
        c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T8-O1", "reservation_id": "rsv_t8_o1",
            "serial_no": "RX-T8-L", "now_at": "2030-05-08T09:00:00Z"}, 201)

        # O2 needs loop at North from 10:05; at 10:05 O1 is past its agreed
        # end and still out -> RX-T8-L is excluded from arrangement -> pending.
        self.reservation("rsv_t8_o2", "book_rx_t8", ["loop"],
                         "desk_t8_n", "desk_t8_n",
                         "2030-05-08T10:05:00Z", "2030-05-08T11:30:00Z",
                         now="2030-05-08T10:00:00Z")
        o2 = c.get("/api/tour/receivers/reservations/rsv_t8_o2",
                   now="2030-05-08T10:05:00Z")
        self.assertEqual("pending_coordination", o2["arrangement"])

        # Actual return at 10:10 brings the unit back to the North desk;
        # the same rule re-evaluates and O2 becomes arrangeable.
        c.post("/api/tour/receivers/handovers/HO-T8-O1/return", {
            "desk_id": "desk_t8_n", "returned_at": "2030-05-08T10:10:00Z",
            "now_at": "2030-05-08T10:10:00Z"}, 200)
        o2b = c.get("/api/tour/receivers/reservations/rsv_t8_o2",
                    now="2030-05-08T10:10:00Z")
        self.assertEqual("arrangeable", o2b["arrangement"])
        self.assertEqual("RX-T8-L", o2b["predicted_flow"]["serial_no"])
        c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T8-O2", "reservation_id": "rsv_t8_o2",
            "serial_no": "RX-T8-L", "now_at": "2030-05-08T10:10:00Z"}, 201)
        c.post("/api/tour/receivers/handovers/HO-T8-O2/return", {
            "desk_id": "desk_t8_n", "returned_at": "2030-05-08T11:30:00Z",
            "now_at": "2030-05-08T11:30:00Z"}, 200)

    # ------------------------------------------------------------- 09 concurrency
    def test_09_concurrent_scans_of_same_device_book_at_most_one_loan(self) -> None:
        c = self.client
        self.make_group("t9", day=9, booking_id="book_rx_t9")
        self.desk("desk_t9_e")
        self.device("RX-T9-C", [], "desk_t9_e")
        now_real = datetime.now(timezone.utc)
        start = iso(now_real - timedelta(minutes=2))
        end = iso(now_real + timedelta(hours=2))
        self.reservation("rsv_t9_c", "book_rx_t9", [], "desk_t9_e", "desk_t9_e",
                         start, end)
        rsv = c.get("/api/tour/receivers/reservations/rsv_t9_c")
        self.assertEqual("arrangeable", rsv["arrangement"])

        barrier = threading.Barrier(16)
        results: list[tuple[int, str]] = []
        lock = threading.Lock()

        def scan(i: int) -> None:
            barrier.wait()
            status, payload = c.call("POST", "/api/tour/receivers/issue", {
                "handover_no": f"HO-T9-C{i:02d}", "reservation_id": "rsv_t9_c",
                "serial_no": "RX-T9-C"})
            code = payload.get("error", {}).get("code") if isinstance(payload, dict) else None
            with lock:
                results.append((status, code or payload.get("handover_no") if isinstance(payload, dict) else None))

        threads = [threading.Thread(target=scan, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        successes = [r for r in results if r[0] == 201]
        self.assertEqual(1, len(successes), f"expected exactly one loan, got {results}")
        self.assertTrue(all(status < 500 for status, _ in results), results)
        opens = c.get("/api/tour/receivers/handovers?serial_no=RX-T9-C&status=open")
        self.assertEqual(1, opens["count"])
        self.assertEqual("issued", c.get("/api/tour/receivers/reservations/rsv_t9_c")["status"])
        dev = c.get("/api/tour/receivers/devices/RX-T9-C")
        self.assertEqual("lent", dev["status"])

    # ------------------------------------------------------------- 10 board separation
    def test_10_board_separates_arrangement_from_physical_location(self) -> None:
        c = self.client
        self.make_group("t10", day=10, booking_id="book_rx_t10")
        self.desk("desk_t10_e")
        self.device("RX-T10-1", ["fm"], "desk_t10_e")
        self.reservation("rsv_t10_a", "book_rx_t10", ["fm"],
                         "desk_t10_e", "desk_t10_e",
                         "2030-05-10T09:00:00Z", "2030-05-10T10:00:00Z",
                         now="2030-05-10T08:30:00Z")
        board = c.get("/api/tour/receivers/board", now="2030-05-10T08:30:00Z")
        self.assertIn("desks", board)
        self.assertIn("devices", board)
        self.assertIn("reservations", board)
        self.assertIn("predicted_flows", board)
        self.assertIn("open_handovers", board)
        counts = board["arrangement_counts"]
        self.assertEqual(1, counts["arrangeable"])
        self.assertEqual(0, counts["pending_coordination"])

        c.post("/api/tour/receivers/issue", {
            "handover_no": "HO-T10-A", "reservation_id": "rsv_t10_a",
            "serial_no": "RX-T10-1", "now_at": "2030-05-10T09:00:00Z"}, 201)
        # The reservation query still speaks in arrangement terms (now issued);
        # the device query speaks physical truth (with borrower).
        rsv = c.get("/api/tour/receivers/reservations/rsv_t10_a")
        self.assertEqual("issued", rsv["status"])
        self.assertIsNone(rsv["arrangement"])
        dev = c.get("/api/tour/receivers/devices/RX-T10-1")
        self.assertEqual("with_borrower", dev["location"]["kind"])
        self.assertEqual("book_rx_t10", dev["location"]["booking_id"])
        hos = c.get("/api/tour/receivers/handovers?booking_id=book_rx_t10")
        self.assertEqual(["HO-T10-A"], [h["handover_no"] for h in hos["handovers"]])
        # Root index advertises the receiver endpoints.
        _, index = c.call("GET", "/")
        self.assertTrue(any("/api/tour/receivers/issue" in e for e in index["endpoints"]))


class ReceiverRestartTest(unittest.TestCase):
    def test_11_restart_preserves_reservations_and_open_loans(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(tmp.name) / "restart-receivers.db")

        def start():
            server = create_server("127.0.0.1", 0, db_path)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            return server, thread, Api(f"http://127.0.0.1:{server.server_address[1]}")

        server, thread, c = start()
        try:
            c.post("/api/tour/sessions", {
                "session_id": "tsess_rx_restart", "title": "重启场次",
                "planned_start_at": "2030-06-01T09:00:00Z", "planned_end_at": "2030-06-01T12:00:00Z",
                "capacity_regular": 20, "capacity_wheelchair": 4}, 201)
            c.post("/api/tour/bookings", {
                "booking_id": "book_rx_restart", "leader_name": "重启团",
                "regular_count": 1, "wheelchair_count": 0,
                "route": ["tsess_rx_restart"]}, 201)
            c.post("/api/tour/receivers/desks", {"desk_id": "desk_r_e", "name": "重启东馆"}, 201)
            c.post("/api/tour/receivers/devices",
                   {"serial_no": "RX-R-1", "features": ["fm", "loop"], "desk_id": "desk_r_e"}, 201)
            c.post("/api/tour/receivers/reservations", {
                "reservation_id": "rsv_r_open", "booking_id": "book_rx_restart",
                "features": ["fm", "loop"], "pickup_desk_id": "desk_r_e",
                "return_desk_id": "desk_r_w",
                "start_at": "2030-06-01T09:00:00Z", "end_at": "2030-06-01T10:00:00Z"}, 201,
                now="2030-06-01T08:30:00Z")
            c.post("/api/tour/receivers/reservations", {
                "reservation_id": "rsv_r_booked", "booking_id": "book_rx_restart",
                "features": ["fm"], "pickup_desk_id": "desk_r_w",
                "return_desk_id": "desk_r_e",
                "start_at": "2030-06-01T10:00:00Z", "end_at": "2030-06-01T11:00:00Z"}, 201,
                now="2030-06-01T08:30:00Z")
            c.post("/api/tour/receivers/issue", {
                "handover_no": "HO-R-OPEN", "reservation_id": "rsv_r_open",
                "serial_no": "RX-R-1", "now_at": "2030-06-01T09:00:00Z"}, 201)
        finally:
            server.shutdown()
            server.bookings.stop_sweeper()
            server.server_close()
            server.db.close()
            thread.join(timeout=5)

        # Restart the center against the same SQLite file.
        server2, thread2, c2 = start()
        try:
            ho = c2.get("/api/tour/receivers/handovers/HO-R-OPEN")
            self.assertEqual("open", ho["status"])
            self.assertEqual("RX-R-1", ho["serial_no"])
            rsv = c2.get("/api/tour/receivers/reservations/rsv_r_open")
            self.assertEqual("issued", rsv["status"])
            dev = c2.get("/api/tour/receivers/devices/RX-R-1")
            self.assertEqual("lent", dev["status"])
            self.assertEqual("HO-R-OPEN", dev["location"]["handover_no"])
            # The still-unpicked reservation is re-evaluated after restart.
            booked = c2.get("/api/tour/receivers/reservations/rsv_r_booked",
                            now="2030-06-01T09:05:00Z")
            self.assertEqual("booked", booked["status"])
            self.assertEqual("arrangeable", booked["arrangement"])
            # The open loan can be returned after restart.
            ret = c2.post("/api/tour/receivers/handovers/HO-R-OPEN/return", {
                "desk_id": "desk_r_w", "returned_at": "2030-06-01T10:00:00Z",
                "now_at": "2030-06-01T10:00:00Z"}, 200)
            self.assertEqual("returned", ret["status"])
            dev2 = c2.get("/api/tour/receivers/devices/RX-R-1")
            self.assertEqual("available", dev2["status"])
            self.assertEqual("desk_r_w", dev2["location"]["desk_id"])
        finally:
            server2.shutdown()
            server2.bookings.stop_sweeper()
            server2.server_close()
            server2.db.close()
            thread2.join(timeout=5)
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
