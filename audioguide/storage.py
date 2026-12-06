"""SQLite persistence for the guided-narration handoff service."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS people (
    person_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    roles_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scripts (
    script_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    current_revision_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS script_revisions (
    revision_id TEXT PRIMARY KEY,
    script_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    note TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(script_id, version)
);

CREATE TABLE IF NOT EXISTS paragraphs (
    paragraph_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL,
    paragraph_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    title TEXT,
    delivery_mode TEXT NOT NULL DEFAULT 'verbatim',
    UNIQUE(revision_id, paragraph_key)
);

CREATE TABLE IF NOT EXISTS sentences (
    sentence_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL,
    paragraph_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    occurrence_no INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_norm TEXT NOT NULL,
    requirement TEXT NOT NULL DEFAULT 'verbatim',
    UNIQUE(revision_id, paragraph_key, occurrence_no)
);

CREATE TABLE IF NOT EXISTS handovers (
    handover_id TEXT PRIMARY KEY,
    script_id TEXT NOT NULL,
    paragraph_key TEXT NOT NULL,
    title TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    handover_id TEXT,
    script_id TEXT NOT NULL,
    paragraph_key TEXT,
    shift_index INTEGER NOT NULL DEFAULT 1,
    narrator_id TEXT,
    revision_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    planned_start_at TEXT,
    planned_end_at TEXT,
    actual_start_at TEXT,
    actual_end_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff_assignments (
    assignment_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    role TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_assignments_person_time
    ON staff_assignments(person_id, role, start_at, end_at);
CREATE INDEX IF NOT EXISTS idx_assignments_session
    ON staff_assignments(session_id, role, status);

CREATE TABLE IF NOT EXISTS narration_events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    narrator_id TEXT,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'registered',
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS narration_claims (
    claim_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    sentence_id TEXT,
    paragraph_key TEXT NOT NULL,
    occurrence_no INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_norm TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    UNIQUE(event_id, paragraph_key, occurrence_no, content_norm)
);

CREATE INDEX IF NOT EXISTS idx_claims_session ON narration_claims(session_id);
CREATE INDEX IF NOT EXISTS idx_claims_event ON narration_claims(event_id);

CREATE TABLE IF NOT EXISTS proof_reviews (
    review_id TEXT PRIMARY KEY,
    event_id TEXT,
    interval_id TEXT,
    session_id TEXT NOT NULL,
    reviewer_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    note TEXT,
    changes_json TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(reviewer_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS verification_intervals (
    interval_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    transcriber_id TEXT NOT NULL,
    assignment_id TEXT,
    source_event_id TEXT,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',
    note TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    UNIQUE(session_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_verification_transcriber_time
    ON verification_intervals(transcriber_id, status, start_at, end_at);
CREATE INDEX IF NOT EXISTS idx_verification_session
    ON verification_intervals(session_id, status);

CREATE TABLE IF NOT EXISTS verified_links (
    link_id TEXT PRIMARY KEY,
    interval_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    sentence_id TEXT,
    paragraph_key TEXT NOT NULL,
    occurrence_no INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_norm TEXT NOT NULL,
    coverage TEXT NOT NULL DEFAULT 'full',
    fragment TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(interval_id, paragraph_key, occurrence_no, content_norm)
);

CREATE INDEX IF NOT EXISTS idx_links_identity
    ON verified_links(session_id, paragraph_key, occurrence_no, content_norm);
CREATE INDEX IF NOT EXISTS idx_links_interval ON verified_links(interval_id);

CREATE TABLE IF NOT EXISTS equivalence_proofs (
    proof_id TEXT PRIMARY KEY,
    script_id TEXT NOT NULL,
    from_revision_id TEXT NOT NULL,
    to_revision_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    editor_id TEXT,
    status TEXT NOT NULL DEFAULT 'submitted',
    note TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_note TEXT,
    UNIQUE(script_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS equivalence_mappings (
    mapping_id TEXT PRIMARY KEY,
    proof_id TEXT NOT NULL,
    source_revision_id TEXT NOT NULL,
    source_sentence_id TEXT,
    source_paragraph_key TEXT NOT NULL,
    source_occurrence_no INTEGER NOT NULL,
    source_content TEXT NOT NULL,
    source_content_norm TEXT NOT NULL,
    target_revision_id TEXT NOT NULL,
    target_sentence_id TEXT,
    target_paragraph_key TEXT NOT NULL,
    target_occurrence_no INTEGER NOT NULL,
    target_content TEXT NOT NULL,
    target_content_norm TEXT NOT NULL,
    relation TEXT NOT NULL DEFAULT 'align',
    coverage TEXT NOT NULL DEFAULT 'full',
    source_fragment TEXT,
    target_fragment TEXT,
    position INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_mappings_proof ON equivalence_mappings(proof_id);
CREATE INDEX IF NOT EXISTS idx_mappings_target
    ON equivalence_mappings(target_revision_id, target_paragraph_key, target_occurrence_no, target_content_norm);

CREATE TABLE IF NOT EXISTS continuation_lists (
    list_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'session',
    include_reuse INTEGER NOT NULL DEFAULT 0,
    resume_json TEXT,
    summary_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS continuation_items (
    item_id TEXT PRIMARY KEY,
    list_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    paragraph_key TEXT NOT NULL,
    occurrence_no INTEGER NOT NULL,
    content_norm TEXT NOT NULL,
    content TEXT NOT NULL,
    state TEXT NOT NULL,
    segment_state TEXT NOT NULL,
    granted INTEGER NOT NULL DEFAULT 0,
    grant_kind TEXT,
    authorization_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(list_id, paragraph_key, occurrence_no, content_norm)
);

CREATE INDEX IF NOT EXISTS idx_continuation_items_session
    ON continuation_items(session_id, list_id);

-- ======================================================================
-- Accessible museum tour bookings and joint swap plans
-- ======================================================================

CREATE TABLE IF NOT EXISTS tour_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    venue TEXT,
    planned_start_at TEXT NOT NULL,
    planned_end_at TEXT NOT NULL,
    actual_start_at TEXT,
    capacity_regular INTEGER NOT NULL,
    capacity_wheelchair INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tour_bookings (
    booking_id TEXT PRIMARY KEY,
    leader_name TEXT NOT NULL,
    contact TEXT,
    regular_count INTEGER NOT NULL,
    wheelchair_count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(idempotency_key)
);

CREATE TABLE IF NOT EXISTS tour_booking_stops (
    stop_id TEXT PRIMARY KEY,
    booking_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    UNIQUE(booking_id, session_id),
    UNIQUE(booking_id, position)
);

CREATE INDEX IF NOT EXISTS idx_tour_stops_session ON tour_booking_stops(session_id);
CREATE INDEX IF NOT EXISTS idx_tour_stops_booking ON tour_booking_stops(booking_id);

CREATE TABLE IF NOT EXISTS tour_swap_plans (
    plan_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending',
    confirm_deadline TEXT NOT NULL,
    invalidate_reason TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    finalized_at TEXT,
    UNIQUE(idempotency_key)
);

CREATE TABLE IF NOT EXISTS tour_swap_plan_groups (
    group_row_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    original_route_json TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    selected_rank INTEGER NOT NULL,
    selected_route_json TEXT NOT NULL,
    UNIQUE(plan_id, booking_id)
);

CREATE INDEX IF NOT EXISTS idx_swap_groups_booking ON tour_swap_plan_groups(booking_id);
CREATE INDEX IF NOT EXISTS idx_swap_groups_plan ON tour_swap_plan_groups(plan_id);

CREATE TABLE IF NOT EXISTS tour_swap_decisions (
    decision_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    UNIQUE(plan_id, booking_id)
);

-- ======================================================================
-- Offline gate admission / ticket verification
-- ======================================================================
-- A gate is a physical entrance; every gate is bound to one designated
-- museum terminal that keeps a durable local copy of its authorization
-- slices and release records.
CREATE TABLE IF NOT EXISTS tour_gates (
    gate_id TEXT PRIMARY KEY,
    name TEXT,
    terminal_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Terminal contact book: last time a terminal pulled or pushed.  The center
-- never times out an unsettled slice on its own; this timestamp only lets
-- staff see how stale an old gate is.
CREATE TABLE IF NOT EXISTS tour_terminals (
    terminal_id TEXT PRIMARY KEY,
    last_seen_at TEXT,
    created_at TEXT NOT NULL
);

-- One authorization = one quota slice of one group's ticket at one station
-- (session stop), handed to one gate/terminal.  Quotas are independent for
-- regular seats and wheelchair spots.  Lifecycle:
--   active   -> issued online, terminal may admit against it offline
--   sealed   -> the terminal uploaded the shift-close manifest; the center
--               is waiting for every listed pre-close record
--   settled  -> all manifest records received and reconciled; the slice's
--               unused quota is released back to the group-station pool
CREATE TABLE IF NOT EXISTS tour_admission_auths (
    auth_id TEXT PRIMARY KEY,
    booking_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    regular_quota INTEGER NOT NULL,
    wheelchair_quota INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    idempotency_key TEXT,
    request_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sealed_at TEXT,
    settled_at TEXT,
    settle_summary_json TEXT,
    UNIQUE(idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_adm_auth_booking_session
    ON tour_admission_auths(booking_id, session_id);
CREATE INDEX IF NOT EXISTS idx_adm_auth_terminal ON tour_admission_auths(terminal_id);
CREATE INDEX IF NOT EXISTS idx_adm_auth_gate ON tour_admission_auths(gate_id);
CREATE INDEX IF NOT EXISTS idx_adm_auth_status ON tour_admission_auths(status);

-- Release (admission) records uploaded by terminals.  release_id is minted
-- by the terminal and is the durable identity of one admission batch;
-- (auth_id, request_id) guards re-submission of the same check-in request.
-- A re-send with the same release_id but different content is a conflict and
-- is rejected; the first received record is always preserved.
CREATE TABLE IF NOT EXISTS tour_admission_records (
    release_id TEXT PRIMARY KEY,
    auth_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    request_id TEXT,
    regular_count INTEGER NOT NULL,
    wheelchair_count INTEGER NOT NULL,
    occurred_at TEXT,
    client_created_at TEXT,
    payload_hash TEXT NOT NULL,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(auth_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_adm_rec_auth ON tour_admission_records(auth_id);
CREATE INDEX IF NOT EXISTS idx_adm_rec_booking_session
    ON tour_admission_records(booking_id, session_id);
CREATE INDEX IF NOT EXISTS idx_adm_rec_terminal ON tour_admission_records(terminal_id);

-- Shift-close (seal) manifests.  Exactly one seal per authorization; the
-- release_ids list is the complete set of records the terminal had persisted
-- when the gate went off shift, so the center knows which records must
-- arrive before the authorization can be settled.
CREATE TABLE IF NOT EXISTS tour_admission_seals (
    seal_id TEXT PRIMARY KEY,
    auth_id TEXT NOT NULL UNIQUE,
    terminal_id TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    sealed_at TEXT NOT NULL,
    release_ids_json TEXT NOT NULL,
    regular_total INTEGER NOT NULL,
    wheelchair_total INTEGER NOT NULL,
    payload_hash TEXT NOT NULL,
    idempotency_key TEXT,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_adm_seal_terminal ON tour_admission_seals(terminal_id);

-- ======================================================================
-- Cross-desk hearing-receiver lending (助听接收机跨服务台借还)
-- ======================================================================
-- A service desk (服务台) is a physical pickup/return point such as the
-- East Hall or West Hall desk.  Desks are also auto-created when a device
-- or reservation references a new desk id, so registration stays optional.
CREATE TABLE IF NOT EXISTS receiver_desks (
    desk_id TEXT PRIMARY KEY,
    name TEXT,
    created_at TEXT NOT NULL
);

-- One row per physical receiver serial.  features_json is the stable set of
-- feature codes the unit supports (e.g. ["fm","loop","bluetooth"]); a
-- reservation's required features must be a subset of ONE device's set --
-- features are never combined across different units.
-- desk_id is the last known physical desk: the registered/current desk for
-- an available device, or the scan-out pickup desk while lent.  The truth
-- about a lent unit ("currently with whom") lives in receiver_handovers.
CREATE TABLE IF NOT EXISTS receiver_devices (
    serial_no TEXT PRIMARY KEY,
    features_json TEXT NOT NULL DEFAULT '[]',
    desk_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'available',  -- available | lent
    note TEXT,
    location_since_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rdev_desk ON receiver_devices(desk_id);
CREATE INDEX IF NOT EXISTS idx_rdev_status ON receiver_devices(status);

-- One reservation binds exactly one valid tour registration (booking_id).
-- priority_seq is the monotonic first-registration order used by the
-- priority greedy solver (earlier registration wins supply).  The borrow
-- window and the two desks are registered by museum staff and are never
-- rewritten by joint venue swaps.
CREATE TABLE IF NOT EXISTS receiver_reservations (
    priority_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT UNIQUE NOT NULL,
    booking_id TEXT NOT NULL,
    features_json TEXT NOT NULL DEFAULT '[]',
    pickup_desk_id TEXT NOT NULL,
    return_desk_id TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'booked',
    -- booked | issued | returned | cancelled | expired
    cancel_reason TEXT,
    idempotency_key TEXT UNIQUE,
    handover_no TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rres_booking ON receiver_reservations(booking_id);
CREATE INDEX IF NOT EXISTS idx_rres_status ON receiver_reservations(status);
CREATE INDEX IF NOT EXISTS idx_rres_handover ON receiver_reservations(handover_no);

-- One handover order (交接单号) = one scan-out loan of one serial against
-- one reservation.  handover_no is the idempotency identity: an exact
-- re-send returns the original row; the same number with changed content
-- is rejected.  The partial unique index guarantees at most one OPEN loan
-- per serial at the database level (concurrent scans can only book one).
CREATE TABLE IF NOT EXISTS receiver_handovers (
    handover_no TEXT PRIMARY KEY,
    loan_id TEXT NOT NULL UNIQUE,
    reservation_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    serial_no TEXT NOT NULL,
    pickup_desk_id TEXT NOT NULL,
    return_desk_id TEXT NOT NULL,
    planned_start_at TEXT NOT NULL,
    planned_end_at TEXT NOT NULL,
    features_json TEXT NOT NULL DEFAULT '[]',
    issued_at TEXT NOT NULL,
    operator TEXT,
    note TEXT,
    payload_hash TEXT NOT NULL,
    request_json TEXT,
    status TEXT NOT NULL DEFAULT 'open',  -- open | returned
    created_at TEXT NOT NULL,
    returned_at TEXT,
    actual_return_desk_id TEXT,
    return_note TEXT,
    return_record_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_rho_serial_status ON receiver_handovers(serial_no, status);
CREATE INDEX IF NOT EXISTS idx_rho_reservation ON receiver_handovers(reservation_id);
CREATE INDEX IF NOT EXISTS idx_rho_booking ON receiver_handovers(booking_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rho_one_open_per_serial
    ON receiver_handovers(serial_no) WHERE status = 'open';

-- Actual return records: serial + actual desk + actual time.  Returns are
-- always recorded, even when they disturb the predicted chain of later
-- reservations; planning is re-derived from these facts on every query.
CREATE TABLE IF NOT EXISTS receiver_returns (
    return_id TEXT PRIMARY KEY,
    handover_no TEXT NOT NULL UNIQUE,
    loan_id TEXT NOT NULL,
    serial_no TEXT NOT NULL,
    desk_id TEXT NOT NULL,
    returned_at TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rret_serial ON receiver_returns(serial_no);
"""


class Database:
    def __init__(self, path: str = "audioguide.db") -> None:
        self.path = path
        if path != ":memory:":
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value: str | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default
