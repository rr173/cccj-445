"""Stdlib-only HTTP routing and JSON transport."""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qsl, urlparse

from .admissions import AdmissionService
from .booking import BookingService
from .domain import ApiError
from .receivers import ReceiverService, bind_request_now
from .service import Service
from .storage import Database


class ApiHandler(BaseHTTPRequestHandler):
    service: Service
    bookings: BookingService
    admissions: AdmissionService
    receivers: ReceiverService

    server_version = "VolunteerGuide/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep local terminal output compact.
        print(f"[http] {self.address_string()} - {fmt % args}")

    # ------------------------------------------------------------- transport
    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Idempotency-Key")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, exc: ApiError) -> None:
        self._send_json(exc.status, {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        })

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 20 * 1024 * 1024:
            raise ApiError(413, "payload_too_large", "请求体超过 20MB")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "invalid_json", f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ApiError(400, "invalid_body", "JSON 请求体必须是对象")
        return value

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {key: value for key, value in parse_qsl(parsed.query, keep_blank_values=True)}

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Idempotency-Key")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = re.sub(r"/+$", "", parsed.path) or "/"
        query = self._query()
        body: dict[str, Any] = {}
        if method == "POST":
            try:
                body = self._read_body()
                idem = self.headers.get("Idempotency-Key")
                if idem and not body.get("idempotency_key"):
                    body["idempotency_key"] = idem
            except ApiError as exc:
                self._send_error(exc)
                return
        try:
            with self.service.op_lock:
                status, payload = self.route(method, path, query, body)
            self._send_json(status, payload)
        except ApiError as exc:
            self._send_error(exc)
        except Exception as exc:  # pragma: no cover - defensive server boundary
            self._send_json(500, {"error": {"code": "internal_error", "message": str(exc)}})
            raise

    # --------------------------------------------------------------- routing
    def route(self, method: str, path: str, query: dict[str, str], body: dict[str, Any]) -> tuple[int, Any]:
        if path.startswith("/api/tour/"):
            return self.route_tour(method, path, query, body)

        s = self.service

        if path == "/healthz":
            return 200, {"ok": True, "service": "volunteer-guide-backend", "time": _now()}
        if path == "/":
            return 200, {
                "service": "volunteer-guide-backend",
                "docs": "/README.md (project file)",
                "endpoints": [
                    "GET /healthz", "GET/POST /api/people",
                    "GET/POST /api/scripts", "POST /api/scripts/{id}/revisions",
                    "GET /api/scripts/{id}/diff",
                    "GET/POST /api/handovers", "GET /api/handovers/{id}",
                    "GET/POST /api/sessions", "GET /api/sessions/{id}",
                    "POST /api/sessions/{id}/staff-change",
                    "POST/GET /api/sessions/{id}/continuation-list",
                    "GET /api/sessions/{id}/resume-guidance",
                    "POST/GET /api/sessions/{id}/narration-events",
                    "GET /api/proofreading/queue",
                    "POST /api/proofreading/events/{event_id}/review",
                    "GET/POST /api/verifications",
                    "POST /api/verifications/{id}/revoke",
                    "GET/POST /api/transcriber-schedules",
                    "GET/POST /api/equivalence-proofs",
                    "POST /api/equivalence-proofs/{id}/accept|reject",
                    "GET /api/gaps",
                    "GET /api/sessions/{id}/audience-view",
                    "GET/POST /api/tour/sessions",
                    "POST /api/tour/sessions/{id}/start",
                    "GET /api/tour/sessions/{id}/roster",
                    "GET/POST /api/tour/bookings",
                    "POST /api/tour/bookings/{id}/cancel",
                    "GET/POST /api/tour/swap-plans",
                    "POST /api/tour/swap-plans/{id}/accept|reject",
                    "GET/POST /api/tour/gates",
                    "GET/POST /api/tour/admissions/authorizations",
                    "GET /api/tour/admissions/authorizations/{id}",
                    "POST /api/tour/admissions/authorizations/{id}/reconcile",
                    "GET /api/tour/admissions/session-summary?session_id=",
                    "GET /api/tour/admissions/bookings/{id}/ledger",
                    "GET /api/tour/terminals/{terminal_id}/authorizations",
                    "POST /api/tour/terminals/{terminal_id}/records",
                    "POST /api/tour/terminals/{terminal_id}/seals",
                    "GET/POST /api/tour/receivers/desks",
                    "GET/POST /api/tour/receivers/devices",
                    "GET /api/tour/receivers/devices/{serial}",
                    "POST /api/tour/receivers/devices/{serial}/location",
                    "GET/POST /api/tour/receivers/reservations",
                    "GET /api/tour/receivers/reservations/{id}",
                    "POST /api/tour/receivers/reservations/{id}/cancel",
                    "POST /api/tour/receivers/issue",
                    "POST /api/tour/receivers/returns",
                    "GET /api/tour/receivers/handovers",
                    "GET /api/tour/receivers/handovers/{no}",
                    "POST /api/tour/receivers/handovers/{no}/return",
                    "GET /api/tour/receivers/board",
                ],
            }

        # People
        if path == "/api/people":
            if method == "GET":
                return 200, s.list_people(query.get("role"))
            if method == "POST":
                return 201, s.create_person(body)
        m = re.fullmatch(r"/api/people/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_person(m.group(1))

        # Scripts and revisions
        if path == "/api/scripts":
            if method == "GET":
                return 200, s.list_scripts()
            if method == "POST":
                return 201, s.create_script(body)
        m = re.fullmatch(r"/api/scripts/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_script(m.group(1))

        m = re.fullmatch(r"/api/scripts/([^/]+)/revisions", path)
        if m and method == "POST":
            return 201, s.create_revision(m.group(1), body)

        m = re.fullmatch(r"/api/scripts/([^/]+)/revisions/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_revision(m.group(2))

        m = re.fullmatch(r"/api/scripts/([^/]+)/diff", path)
        if m and method == "GET":
            script = s.get_script(m.group(1))
            from_rev = query.get("from") or script["current_revision_id"]
            to_rev = query.get("to") or script["current_revision_id"]
            old = s.get_revision(from_rev)
            new = s.get_revision(to_rev)
            from .domain import diff_sentence_lists
            old_sentences = [x for p in old["paragraphs"] for x in p["sentences"]]
            new_sentences = [x for p in new["paragraphs"] for x in p["sentences"]]
            return 200, {
                "script_id": m.group(1),
                "from_revision_id": from_rev,
                "to_revision_id": to_rev,
                "diff": diff_sentence_lists(old_sentences, new_sentences),
            }

        # Handovers
        if path == "/api/handovers":
            if method == "GET":
                return 200, s.list_handovers(query.get("script_id"))
            if method == "POST":
                return 201, s.create_handover(body)
        m = re.fullmatch(r"/api/handovers/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_handover(m.group(1))
        m = re.fullmatch(r"/api/handovers/([^/]+)/audience-view", path)
        if m and method == "GET":
            handover = s.get_handover(m.group(1))
            # Aggregate the handover through gap-style coverage and render all
            # sessions' confirmed credits as one segment audience view.
            gaps = s.view_gaps({"handover_id": m.group(1), "scope": "handover",
                                "revision_id": query.get("revision_id")})
            return 200, {"handover_id": m.group(1), "audience_gap_view": gaps}

        # Sessions
        if path == "/api/sessions":
            if method == "GET":
                return 200, s.list_sessions(
                    script_id=query.get("script_id"),
                    handover_id=query.get("handover_id"),
                    paragraph_key=query.get("paragraph_key") or query.get("segment_key"),
                    narrator_id=query.get("narrator_id"),
                    transcriber_id=query.get("transcriber_id"),
                    status=query.get("status"),
                )
            if method == "POST":
                return 201, s.create_session(body)

        m = re.fullmatch(r"/api/sessions/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_session(m.group(1))

        m = re.fullmatch(r"/api/sessions/([^/]+)/(start|end)", path)
        if m and method == "POST":
            status = "live" if m.group(2) == "start" else "ended"
            return 200, s.update_session_status(m.group(1), status)

        m = re.fullmatch(r"/api/sessions/([^/]+)/staff-change", path)
        if m and method == "POST":
            return 200, s.staff_change(m.group(1), body)

        m = re.fullmatch(r"/api/sessions/([^/]+)/continuation-list", path)
        if m:
            if method == "POST":
                return 201, s.issue_continuation_list(m.group(1), body)
            if method == "GET":
                latest = s.latest_continuation_list(m.group(1))
                if latest and not query.get("revision_id"):
                    return 200, latest
                session = s.get_session(m.group(1))
                rid = query.get("revision_id") or session.get("revision_id")
                revision = s.get_revision(rid)
                scope = query.get("scope") or ("handover" if session.get("handover_id") else "session")
                checklist = s.build_checklist(
                    session, revision, scope=scope,
                    include_reuse=_bool(query.get("include_reuse", "false")),
                )
                checklist["issued"] = False
                checklist["session_id"] = m.group(1)
                return 200, checklist

        m = re.fullmatch(r"/api/sessions/([^/]+)/continuation-lists", path)
        if m and method == "POST":
            return 201, s.issue_continuation_list(m.group(1), body)

        m = re.fullmatch(r"/api/continuation-lists/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_continuation_list(m.group(1))

        m = re.fullmatch(r"/api/sessions/([^/]+)/resume-guidance", path)
        if m and method == "GET":
            return 200, s.resume_guidance(m.group(1), query.get("revision_id"))

        m = re.fullmatch(r"/api/sessions/([^/]+)/narration-events", path)
        if m:
            if method == "POST":
                return 201, s.register_narration(m.group(1), body)
            if method == "GET":
                return 200, s.list_narration_events(
                    session_id=m.group(1), status=query.get("status"), narrator_id=query.get("narrator_id")
                )

        m = re.fullmatch(r"/api/narration-events/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_narration_event(m.group(1))

        # Proofreading and verification
        if path == "/api/proofreading/queue" and method == "GET":
            return 200, s.list_narration_events(
                session_id=query.get("session_id"), status=query.get("status")
            )
        m = re.fullmatch(r"/api/proofreading/events/([^/]+)/review", path)
        if m and method == "POST":
            return 200, s.review_event(m.group(1), body)

        if path == "/api/verifications":
            if method == "GET":
                return 200, s.list_verifications(
                    session_id=query.get("session_id"),
                    transcriber_id=query.get("transcriber_id"),
                    status=query.get("status"),
                )
            if method == "POST":
                return 201, s.create_verification(body)
        m = re.fullmatch(r"/api/verifications/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_verification(m.group(1))
        m = re.fullmatch(r"/api/verifications/([^/]+)/revoke", path)
        if m and method == "POST":
            return 200, s.revoke_verification(m.group(1), body)

        # Scheduling
        if path == "/api/transcriber-schedules":
            if method == "GET":
                return 200, s.list_assignments(
                    person_id=query.get("transcriber_id") or query.get("person_id"),
                    session_id=query.get("session_id"),
                    role="transcriber",
                    active_only=_bool(query.get("active_only", "false")),
                )
            if method == "POST":
                body.setdefault("role", "transcriber")
                return 201, s.create_assignment(body)
        if path == "/api/assignments" and method == "GET":
            return 200, s.list_assignments(
                session_id=query.get("session_id"),
                person_id=query.get("person_id"),
                role=query.get("role"),
                active_only=_bool(query.get("active_only", "false")),
            )
        m = re.fullmatch(r"/api/assignments/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_assignment(m.group(1))

        # Equivalence proofs
        if path == "/api/equivalence-proofs":
            if method == "GET":
                return 200, s.list_equivalence_proofs(
                    script_id=query.get("script_id"),
                    session_id=query.get("session_id"),
                    status=query.get("status"),
                )
            if method == "POST":
                return 201, s.create_equivalence_proof(body)
        m = re.fullmatch(r"/api/equivalence-proofs/([^/]+)", path)
        if m and method == "GET":
            return 200, s.get_equivalence_proof(m.group(1))
        m = re.fullmatch(r"/api/equivalence-proofs/([^/]+)/accept", path)
        if m and method == "POST":
            return 200, s.decide_equivalence_proof(m.group(1), body, True)
        m = re.fullmatch(r"/api/equivalence-proofs/([^/]+)/reject", path)
        if m and method == "POST":
            return 200, s.decide_equivalence_proof(m.group(1), body, False)

        # Gaps and audience views
        if path == "/api/gaps" and method == "GET":
            return 200, s.view_gaps(query)
        m = re.fullmatch(r"/api/sessions/([^/]+)/audience-view", path)
        if m and method == "GET":
            return 200, s.audience_view(m.group(1), query.get("revision_id"))

        raise ApiError(404, "not_found", f"没有这个本地接口: {method} {path}", {"path": path})


    # --------------------------------------------------------- tour bookings
    def route_tour(self, method: str, path: str, query: dict[str, str], body: dict[str, Any]) -> tuple[int, Any]:
        b = self.bookings

        # Tour sessions (guided sessions with regular + wheelchair capacity)
        if path == "/api/tour/sessions":
            if method == "GET":
                include_open = not _bool(query.get("unstarted_only", "false"))
                return 200, b.list_tour_sessions(include_open=include_open)
            if method == "POST":
                return 201, b.create_tour_session(body)
        m = re.fullmatch(r"/api/tour/sessions/([^/]+)", path)
        if m and method == "GET":
            return 200, b.get_tour_session(m.group(1))
        m = re.fullmatch(r"/api/tour/sessions/([^/]+)/start", path)
        if m and method == "POST":
            return 200, b.start_tour_session(m.group(1), body)
        m = re.fullmatch(r"/api/tour/sessions/([^/]+)/roster", path)
        if m and method == "GET":
            session_id = m.group(1)
            data = b.get_tour_session(session_id)
            return 200, {
                "session_id": session_id,
                "title": data["title"],
                "is_open": data["is_open"],
                "effective_start_at": data["effective_start_at"],
                "roster": data["roster"],
                "capacity_regular": data["capacity_regular"],
                "capacity_wheelchair": data["capacity_wheelchair"],
                "booked_regular": data["booked_regular"],
                "booked_wheelchair": data["booked_wheelchair"],
                "reserved_regular": data["reserved_regular"],
                "reserved_wheelchair": data["reserved_wheelchair"],
                "available_regular": data["available_regular"],
                "available_wheelchair": data["available_wheelchair"],
            }

        # Group bookings
        if path == "/api/tour/bookings":
            if method == "GET":
                return 200, b.list_bookings(query.get("status"))
            if method == "POST":
                booking, created = b.create_booking(body)
                return (201 if created else 200), booking
        m = re.fullmatch(r"/api/tour/bookings/([^/]+)", path)
        if m and method == "GET":
            return 200, b.get_booking(m.group(1))
        m = re.fullmatch(r"/api/tour/bookings/([^/]+)/cancel", path)
        if m and method == "POST":
            return 200, b.cancel_booking(m.group(1), body)

        # Joint swap plans
        if path == "/api/tour/swap-plans":
            if method == "GET":
                return 200, b.list_swap_plans(
                    status=query.get("status"), booking_id=query.get("booking_id")
                )
            if method == "POST":
                plan, created = b.create_swap_plan(body)
                return (201 if created else 200), plan
        m = re.fullmatch(r"/api/tour/swap-plans/([^/]+)", path)
        if m and method == "GET":
            return 200, b.get_swap_plan(m.group(1))
        m = re.fullmatch(r"/api/tour/swap-plans/([^/]+)/(accept|reject)", path)
        if m and method == "POST":
            body = dict(body)
            body.setdefault("decision", m.group(2))
            return 200, b.decide_swap_plan(m.group(1), body, decision_override=m.group(2))
        m = re.fullmatch(r"/api/tour/swap-plans/([^/]+)/decisions", path)
        if m and method == "POST":
            return 200, b.decide_swap_plan(m.group(1), body)

        # ------------------------------------------------- offline gate admission
        a = self.admissions

        if path == "/api/tour/gates":
            if method == "GET":
                return 200, a.list_gates()
            if method == "POST":
                return 201, a.register_gate(body)

        if path == "/api/tour/admissions/authorizations":
            if method == "GET":
                return 200, a.list_authorizations(query)
            if method == "POST":
                auth, created = a.issue_authorization(body)
                return (201 if created else 200), auth
        m = re.fullmatch(r"/api/tour/admissions/authorizations/([^/]+)", path)
        if m and method == "GET":
            return 200, a.get_authorization(m.group(1))
        m = re.fullmatch(r"/api/tour/admissions/authorizations/([^/]+)/reconcile", path)
        if m and method == "POST":
            return 200, a.reconcile(m.group(1))

        if path == "/api/tour/admissions/session-summary" and method == "GET":
            session_id = query.get("session_id") or query.get("session")
            if not session_id:
                raise ApiError(400, "missing_session_id", "必须提供 session_id 查询参数")
            return 200, a.session_summary(session_id)

        m = re.fullmatch(r"/api/tour/admissions/bookings/([^/]+)/ledger", path)
        if m and method == "GET":
            return 200, a.booking_ledger(m.group(1))

        # Terminal pull / upload endpoints (terminal id is in the path and is
        # cross-checked against every authorization and record payload).
        m = re.fullmatch(r"/api/tour/terminals/([^/]+)/authorizations", path)
        if m and method == "GET":
            return 200, a.terminal_authorizations(m.group(1))
        m = re.fullmatch(r"/api/tour/terminals/([^/]+)/records", path)
        if m and method == "POST":
            return 200, a.ingest_records(m.group(1), body)
        m = re.fullmatch(r"/api/tour/terminals/([^/]+)/seals", path)
        if m and method == "POST":
            return 200, a.ingest_seal(m.group(1), body)

        # ------------------------------------------------- cross-desk receivers
        if path == "/api/tour/receivers" or path.startswith("/api/tour/receivers/"):
            return self.route_receivers(method, path, query, body)

        raise ApiError(404, "not_found", f"没有这个本地接口: {method} {path}", {"path": path})

    # --------------------------------------------------------- receiver lending
    def route_receivers(
        self, method: str, path: str, query: dict[str, str], body: dict[str, Any]
    ) -> tuple[int, Any]:
        r = self.receivers
        # Optional per-request clock for deterministic demos/tests; the
        # default is the real UTC clock.  Bound per request via ContextVar.
        bind_request_now(
            query.get("now")
            or body.get("now_at")
            or body.get("now")
            or self.headers.get("X-Now")
        )

        # Service desks
        if path == "/api/tour/receivers/desks":
            if method == "GET":
                return 200, r.list_desks()
            if method == "POST":
                desk, created = r.register_desk(body)
                return (201 if created else 200), desk

        # Devices
        if path == "/api/tour/receivers/devices":
            if method == "GET":
                return 200, r.list_devices(
                    desk_id=query.get("desk_id"),
                    status=query.get("status"),
                    feature=query.get("feature"),
                    serial_no=query.get("serial_no") or query.get("serial"),
                )
            if method == "POST":
                return 201, r.register_device(body)
        m = re.fullmatch(r"/api/tour/receivers/devices/([^/]+)", path)
        if m and method == "GET":
            return 200, r.get_device(m.group(1))
        m = re.fullmatch(r"/api/tour/receivers/devices/([^/]+)/location", path)
        if m and method == "POST":
            return 200, r.move_device_location(m.group(1), body)

        # Reservations
        if path == "/api/tour/receivers/reservations":
            if method == "GET":
                return 200, r.list_reservations(
                    status=query.get("status"),
                    booking_id=query.get("booking_id"),
                    arrangement=query.get("arrangement") or query.get("arrangement_status"),
                )
            if method == "POST":
                reservation, created = r.create_reservation(body)
                return (201 if created else 200), reservation
        m = re.fullmatch(r"/api/tour/receivers/reservations/([^/]+)", path)
        if m and method == "GET":
            return 200, r.get_reservation(m.group(1))
        m = re.fullmatch(r"/api/tour/receivers/reservations/([^/]+)/cancel", path)
        if m and method == "POST":
            return 200, r.cancel_reservation(m.group(1), body)

        # Scan-out issuance (handover order) and returns
        if path == "/api/tour/receivers/issue" and method == "POST":
            handover, created = r.issue_handover(body)
            return (201 if created else 200), handover
        if path in ("/api/tour/receivers/returns", "/api/tour/receivers/return") and method == "POST":
            return 200, r.return_loan(body)

        # Handover / loan records
        if path in ("/api/tour/receivers/handovers", "/api/tour/receivers/loans"):
            if method == "GET":
                return 200, r.list_handovers(
                    status=query.get("status"),
                    serial_no=query.get("serial_no") or query.get("serial"),
                    booking_id=query.get("booking_id"),
                    reservation_id=query.get("reservation_id"),
                )
        m = re.fullmatch(r"/api/tour/receivers/handovers/([^/]+)", path)
        if m and method == "GET":
            return 200, r.get_handover(m.group(1))
        m = re.fullmatch(r"/api/tour/receivers/handovers/([^/]+)/return", path)
        if m and method == "POST":
            return 200, r.return_loan(body, handover_no=m.group(1))
        m = re.fullmatch(r"/api/tour/receivers/loans/([^/]+)/return", path)
        if m and method == "POST":
            return 200, r.return_loan(body, handover_no=m.group(1))

        # Museum operations board
        if path == "/api/tour/receivers/board" and method == "GET":
            return 200, r.board()

        raise ApiError(404, "not_found", f"没有这个本地接口: {method} {path}", {"path": path})


def _bool(value: str) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _now() -> str:
    from .domain import now_iso

    return now_iso()


def create_server(host: str = "127.0.0.1", port: int = 8000, db_path: str = "audioguide.db") -> ThreadingHTTPServer:
    db = Database(db_path)
    service = Service(db)
    bookings = BookingService(db, op_lock=service.op_lock)
    admissions = AdmissionService(db, op_lock=service.op_lock)
    receivers = ReceiverService(db, op_lock=service.op_lock)
    # Cross-service invariants: booking cancel/swap consult the admission
    # ledger; booking unsubscribe cascades to unpicked receiver
    # reservations; all share the same lock and SQLite file.
    bookings.admissions = admissions
    bookings.receivers = receivers
    handler = type(
        "ConfiguredApiHandler",
        (ApiHandler,),
        {"service": service, "bookings": bookings, "admissions": admissions,
         "receivers": receivers},
    )
    server = ThreadingHTTPServer((host, port), handler)
    server.db = db  # type: ignore[attr-defined]
    server.service = service  # type: ignore[attr-defined]
    server.bookings = bookings  # type: ignore[attr-defined]
    server.admissions = admissions  # type: ignore[attr-defined]
    server.receivers = receivers  # type: ignore[attr-defined]
    bookings.start_sweeper()
    return server
