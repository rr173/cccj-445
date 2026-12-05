"""End-to-end tests for the local HTTP backend and its core invariants."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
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


class BackendHttpTest(unittest.TestCase):
    server = None
    thread = None
    tmp = None
    client: ApiClient

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tmp.name) / "test-audioguide.db")
        cls.server = create_server("127.0.0.1", 0, db_path)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        port = cls.server.server_address[1]
        cls.client = ApiClient(f"http://127.0.0.1:{port}")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        bookings = getattr(cls.server, "bookings", None)
        if bookings is not None:
            bookings.stop_sweeper()
        cls.server.server_close()
        cls.server.db.close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def create_people(self) -> dict[str, str]:
        people = {}
        for key, name, roles in [
            ("editor", "编辑林", ["editor"]),
            ("n1", "讲解员阿南", ["narrator"]),
            ("n2", "讲解员阿北", ["narrator"]),
            ("t1", "听录员小听", ["transcriber"]),
            ("t2", "听录员小录", ["transcriber"]),
            ("t3", "接班听录员小证", ["transcriber"]),
        ]:
            _, person = self.client.post("/api/people", {"name": name, "roles": roles}, 201)
            people[key] = person["person_id"]
        return people

    def test_01_full_two_shift_handoff_edits_proofs_and_gaps(self) -> None:
        c = self.client
        p = self.create_people()

        v1_paragraphs = [{
            "paragraph_key": "p_bronze",
            "title": "青铜展段",
            "delivery_mode": "verbatim",
            "sentences": [
                {"occurrence_no": 1, "content": "展览从这里开始。"},
                {"occurrence_no": 2, "content": "这件器物由青铜铸成。"},
                {"occurrence_no": 3, "content": "左侧是彩绘陶俑。"},
                {"occurrence_no": 4, "content": "右侧是青铜器。"},
            ],
        }]
        _, script = c.post("/api/scripts", {
            "title": "专业展览接续测试",
            "paragraphs": v1_paragraphs,
            "note": "第一场旧稿",
        }, 201)
        script_id = script["script_id"]
        rev1 = script["current_revision"]
        rev1_id = rev1["revision_id"]
        old = {s["occurrence_no"]: s for s in rev1["paragraphs"][0]["sentences"]}

        handover_body = {
            "script_id": script_id,
            "paragraph_key": "p_bronze",
            "title": "青铜段两班接续",
            "sessions": [
                {
                    "shift_index": 1,
                    "narrator_id": p["n1"],
                    "transcriber_id": p["t1"],
                    "start_at": "2026-12-05T09:00:00Z",
                    "end_at": "2026-12-05T10:00:00Z",
                },
                {
                    "shift_index": 2,
                    "narrator_id": p["n2"],
                    "transcriber_id": p["t2"],
                    "start_at": "2026-12-05T10:00:00Z",
                    "end_at": "2026-12-05T11:00:00Z",
                },
            ],
        }
        _, handover = c.post("/api/handovers", handover_body, 201)
        handover_id = handover["handover_id"]
        s1, s2 = [x["session_id"] for x in handover["sessions"]]
        self.assertEqual(2, len(handover["sessions"]))

        # First narrator registers three old sentences for one real interval.
        _, event1 = c.post(f"/api/sessions/{s1}/narration-events", {
            "idempotency_key": "event-s1-001",
            "start_at": "2026-12-05T09:00:00Z",
            "end_at": "2026-12-05T09:08:00Z",
            "note": "开场三句",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": old[1]["content"]},
                {"paragraph_key": "p_bronze", "occurrence_no": 2, "content": old[2]["content"]},
                {"paragraph_key": "p_bronze", "occurrence_no": 3, "content": old[3]["content"]},
            ],
        }, 201)
        self.assertFalse(event1["audience_visible"])

        # Only the same-session synchronous transcriber's proof makes it visible.
        _, reviewed = c.post(f"/api/proofreading/events/{event1['event_id']}/review", {
            "reviewer_id": p["t1"],
            "decision": "confirm",
            "note": "同步听录确认",
        }, 200)
        self.assertEqual("confirmed", reviewed["status"])
        self.assertEqual(3, len(reviewed["verification_intervals"][0]["links"] if False else reviewed["claims"]))

        _, audience1 = c.get(f"/api/sessions/{s1}/audience-view?revision_id={rev1_id}")
        spoken = {x["occurrence_no"]: x["spoken"] for para in audience1["paragraphs"] for x in para["sentences"]}
        self.assertEqual({1: True, 2: True, 3: True, 4: False}, spoken)

        # A late transcription after a manual transcriber change still uses the
        # old transcriber's historical covering assignment.
        _, late_event = c.post(f"/api/sessions/{s1}/narration-events", {
            "idempotency_key": "event-s1-late",
            "start_at": "2026-12-05T09:09:00Z",
            "end_at": "2026-12-05T09:09:30Z",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": old[1]["content"]}
            ],
        }, 201)
        c.post(f"/api/sessions/{s1}/staff-change", {
            "role": "transcriber",
            "person_id": p["t3"],
            "start_at": "2026-12-05T09:10:00Z",
            "reason": "手动换听录员",
        }, 200)
        _, late_review = c.post(f"/api/proofreading/events/{late_event['event_id']}/review", {
            "reviewer_id": p["t1"],
            "decision": "confirm",
        }, 200)
        self.assertEqual("confirmed", late_review["status"])

        # The new transcriber cannot prove an old window before their assignment.
        c.post("/api/verifications", {
            "session_id": s1,
            "transcriber_id": p["t3"],
            "start_at": "2026-12-05T09:09:00Z",
            "end_at": "2026-12-05T09:09:30Z",
            "sentences": [{"revision_id": rev1_id, "sentence_id": old[1]["sentence_id"]}],
        }, 409)
        # The old transcriber cannot prove a window after being replaced.
        c.post("/api/verifications", {
            "session_id": s1,
            "transcriber_id": p["t1"],
            "start_at": "2026-12-05T09:12:00Z",
            "end_at": "2026-12-05T09:13:00Z",
            "sentences": [{"revision_id": rev1_id, "sentence_id": old[1]["sentence_id"]}],
        }, 409)
        # A window straddling the handover boundary has no single same-session
        # synchronous assignee and must be split rather than blindly replayed.
        c.post("/api/verifications", {
            "session_id": s1,
            "transcriber_id": p["t3"],
            "start_at": "2026-12-05T09:09:00Z",
            "end_at": "2026-12-05T09:11:00Z",
            "sentences": [{"revision_id": rev1_id, "sentence_id": old[1]["sentence_id"]}],
        }, 409)

        # Narrator reports the fourth old sentence, but it remains unproven.
        _, pending_s4 = c.post(f"/api/sessions/{s1}/narration-events", {
            "idempotency_key": "event-s1-s4-pending",
            "start_at": "2026-12-05T09:20:00Z",
            "end_at": "2026-12-05T09:21:00Z",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": old[4]["content"]}
            ],
        }, 201)
        self.assertEqual("registered", pending_s4["status"])

        # Same transcriber cannot confirm an overlapping real interval elsewhere.
        c.post("/api/transcriber-schedules", {
            "transcriber_id": p["t1"],
            "session_id": s2,
            "start_at": "2026-12-05T09:05:00Z",
            "end_at": "2026-12-05T09:30:00Z",
        }, 409)
        c.post("/api/verifications", {
            "session_id": s1,
            "transcriber_id": p["t1"],
            "start_at": "2026-12-05T09:01:00Z",
            "end_at": "2026-12-05T09:02:00Z",
            "sentences": [{"revision_id": rev1_id, "sentence_id": old[1]["sentence_id"]}],
        }, 409)

        # Between shifts the editor corrects one sentence, splits one into two,
        # and merges two old sentences into one new sentence.
        v2_paragraphs = [{
            "paragraph_key": "p_bronze",
            "title": "青铜展段（改稿）",
            "delivery_mode": "verbatim",
            "sentences": [
                {"occurrence_no": 1, "content": "展览从这里启程。"},
                {"occurrence_no": 2, "content": "这件器物由青铜"},
                {"occurrence_no": 3, "content": "铸成，距今约两千年。"},
                {"occurrence_no": 4, "content": "左侧是彩绘陶俑，右侧是青铜器。"},
            ],
        }]
        _, rev2 = c.post(f"/api/scripts/{script_id}/revisions", {
            "version": 2,
            "note": "补正用字、拆句、合并",
            "paragraphs": v2_paragraphs,
        }, 201)
        rev2_id = rev2["revision_id"]
        new = {s["occurrence_no"]: s for s in rev2["paragraphs"][0]["sentences"]}

        guidance_path = f"/api/sessions/{s1}/resume-guidance?revision_id={rev2_id}"
        _, guidance = c.get(guidance_path)
        self.assertTrue(guidance["revision_changed"])
        self.assertTrue(any(x["old"]["content"] == old[2]["content"] for x in guidance["diff"]["split_candidates"]))

        # Before acceptance, old evidence does not complete new obligations.
        _, gaps_before = c.get(f"/api/gaps?script_id={script_id}&revision_id={rev2_id}&handover_id={handover_id}")
        self.assertEqual(4, gaps_before["summary"]["missing"])

        proof_body = {
            "script_id": script_id,
            "from_revision_id": rev1_id,
            "to_revision_id": rev2_id,
            "session_id": s1,
            "editor_id": p["editor"],
            "note": "逐句等价证明",
            "mappings": [
                {
                    "relation": "corrected",
                    "source": {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": old[1]["content"]},
                    "target": {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": new[1]["content"]},
                },
                {
                    "relation": "split",
                    "source": {"paragraph_key": "p_bronze", "occurrence_no": 2, "content": old[2]["content"]},
                    "target": {"paragraph_key": "p_bronze", "occurrence_no": 2, "content": new[2]["content"]},
                },
                {
                    "relation": "split",
                    "source": {"paragraph_key": "p_bronze", "occurrence_no": 2, "content": old[2]["content"]},
                    "target": {"paragraph_key": "p_bronze", "occurrence_no": 3, "content": new[3]["content"]},
                },
                {
                    "relation": "merge",
                    "source": {"paragraph_key": "p_bronze", "occurrence_no": 3, "content": old[3]["content"]},
                    "target": {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": new[4]["content"]},
                },
                {
                    "relation": "merge",
                    "source": {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": old[4]["content"]},
                    "target": {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": new[4]["content"]},
                },
            ],
        }
        _, proof = c.post("/api/equivalence-proofs", proof_body, 201)
        proof_id = proof["proof_id"]
        c.post(f"/api/equivalence-proofs/{proof_id}/accept", {"reviewer_id": p["t2"]}, 403)
        _, accepted = c.post(f"/api/equivalence-proofs/{proof_id}/accept", {"reviewer_id": p["t1"]}, 200)
        self.assertEqual("accepted", accepted["status"])

        _, gaps_after = c.get(f"/api/gaps?script_id={script_id}&revision_id={rev2_id}&handover_id={handover_id}")
        summary = gaps_after["summary"]
        self.assertEqual(3, summary["covered"], gaps_after)
        self.assertEqual(1, summary["partial"], gaps_after)
        merged_gap = gaps_after["gaps"][0]
        self.assertEqual(new[4]["content"], merged_gap["content"])
        missing_refs = [x["source_ref"]["occurrence_no"] for x in merged_gap["coverage"]["missing_sources"]]
        self.assertIn(4, missing_refs)

        # The second shift receives a continuation list containing only the
        # unfinished merged fragment as the core authorized continuation.
        _, checklist = c.post(f"/api/sessions/{s2}/continuation-list", {
            "revision_id": rev2_id,
            "scope": "handover",
        }, 201)
        self.assertEqual("handover", checklist["scope"])
        by_occ = {i["occurrence_no"]: i for i in checklist["items"] if i["required"]}
        self.assertEqual("granted", by_occ[4]["authorization"])
        self.assertEqual("continuation", by_occ[4]["grant_kind"])
        self.assertEqual("not_in_continuation", by_occ[1]["authorization"])
        self.assertEqual("not_in_continuation", by_occ[2]["authorization"])
        self.assertEqual("not_in_continuation", by_occ[3]["authorization"])
        self.assertEqual(new[4]["content"], checklist["resume_from"]["content"])
        granted_id = by_occ[4]["authorization_id"]
        self.assertTrue(granted_id)

        # Second continuation can register only the granted unfinished fragment.
        _, m_event = c.post(f"/api/sessions/{s2}/narration-events", {
            "checklist_id": checklist["list_id"],
            "start_at": "2026-12-05T10:00:00Z",
            "end_at": "2026-12-05T10:04:00Z",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": new[4]["content"]}
            ],
        }, 201)
        c.post(f"/api/sessions/{s2}/narration-events", {
            "checklist_id": checklist["list_id"],
            "start_at": "2026-12-05T10:05:00Z",
            "end_at": "2026-12-05T10:06:00Z",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": new[1]["content"]}
            ],
        }, 403)

        # An explicit reuse list permits the same current sentence in the new
        # session; cross-session reuse is allowed while session-local once-only
        # completion remains idempotent.
        _, reuse_list = c.post(f"/api/sessions/{s2}/continuation-list", {
            "revision_id": rev2_id,
            "scope": "handover",
            "include_reuse": True,
        }, 201)
        reuse_by_occ = {i["occurrence_no"]: i for i in reuse_list["items"] if i["required"]}
        self.assertEqual("granted", reuse_by_occ[1]["authorization"])
        self.assertEqual("reuse", reuse_by_occ[1]["grant_kind"])
        _, reuse_event = c.post(f"/api/sessions/{s2}/narration-events", {
            "checklist_id": reuse_list["list_id"],
            "start_at": "2026-12-05T10:06:00Z",
            "end_at": "2026-12-05T10:08:00Z",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": new[1]["content"]}
            ],
        }, 201)
        c.post(f"/api/proofreading/events/{reuse_event['event_id']}/review", {
            "reviewer_id": p["t2"], "decision": "confirm",
        }, 200)
        _, duplicate_reuse = c.post(f"/api/sessions/{s2}/narration-events", {
            "idempotency_key": "s2-reuse-duplicate-claim",
            "start_at": "2026-12-05T10:09:00Z",
            "end_at": "2026-12-05T10:10:00Z",
            "sentences": [
                {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": new[1]["content"]}
            ],
        }, 201)
        c.post(f"/api/proofreading/events/{duplicate_reuse['event_id']}/review", {
            "reviewer_id": p["t2"], "decision": "confirm",
        }, 200)

        _, s2_gaps = c.get(f"/api/gaps?script_id={script_id}&revision_id={rev2_id}&session_id={s2}&scope=session")
        s2_states = {g["occurrence_no"]: g["state"] for g in s2_gaps["paragraphs"][0]["items"]}
        self.assertEqual("covered", s2_states[1])
        self.assertIn(s2_states[2], {"missing", "partial"})
        self.assertIn(s2_states[4], {"missing", "partial"})

        _, audience2 = c.get(f"/api/sessions/{s2}/audience-view?revision_id={rev2_id}")
        visible2 = {x["occurrence_no"]: x["spoken"] for para in audience2["paragraphs"] for x in para["sentences"]}
        self.assertTrue(visible2[1])
        self.assertFalse(visible2[4])  # M registered but not yet proofread

        # Proofreading queue exposes the still-unproven fourth old sentence.
        _, queue = c.get(f"/api/proofreading/queue?session_id={s1}")
        pending_events = [e for e in queue if e["event_id"] == pending_s4["event_id"]]
        self.assertEqual(1, len(pending_events))
        self.assertEqual("registered", pending_events[0]["status"])

    def test_02_same_content_different_occurrence_are_separate(self) -> None:
        c = self.client
        _, editor = c.post("/api/people", {"name": "编号编辑", "roles": ["editor"]}, 201)
        _, narrator = c.post("/api/people", {"name": "编号讲解员", "roles": ["narrator"]}, 201)
        _, transcriber = c.post("/api/people", {"name": "编号听录", "roles": ["transcriber"]}, 201)
        _, script = c.post("/api/scripts", {
            "title": "相同内容编号测试",
            "paragraphs": [{
                "paragraph_key": "p_dup",
                "delivery_mode": "verbatim",
                "sentences": [
                    {"occurrence_no": 1, "content": "一模一样的原句。"},
                    {"occurrence_no": 2, "content": "一模一样的原句。"},
                ],
            }],
        }, 201)
        sid_script = script["script_id"]
        rid = script["current_revision"]["revision_id"]
        _, session = c.post("/api/sessions", {
            "script_id": sid_script,
            "paragraph_key": "p_dup",
            "narrator_id": narrator["person_id"],
            "transcriber_id": transcriber["person_id"],
            "start_at": "2026-12-06T08:00:00Z",
            "end_at": "2026-12-06T09:00:00Z",
        }, 201)
        sid = session["session_id"]
        _, event = c.post(f"/api/sessions/{sid}/narration-events", {
            "start_at": "2026-12-06T08:01:00Z",
            "end_at": "2026-12-06T08:02:00Z",
            "sentences": [
                {"paragraph_key": "p_dup", "occurrence_no": 1, "content": "一模一样的原句。"}
            ],
        }, 201)
        c.post(f"/api/proofreading/events/{event['event_id']}/review", {
            "reviewer_id": transcriber["person_id"], "decision": "confirm",
        }, 200)
        _, gaps = c.get(f"/api/gaps?script_id={sid_script}&revision_id={rid}&session_id={sid}")
        states = {i["occurrence_no"]: i["state"] for p in gaps["paragraphs"] for i in p["items"]}
        self.assertEqual({"1": "covered", "2": "missing"}, {str(k): v for k, v in states.items()})

    def test_03_summary_paragraph_is_not_verbatim_gap(self) -> None:
        c = self.client
        _, script = c.post("/api/scripts", {
            "title": "可摘要段测试",
            "paragraphs": [{
                "paragraph_key": "p_summary",
                "delivery_mode": "summary",
                "sentences": [{"occurrence_no": 1, "content": "这段展品可以自由概述。"}],
            }],
        }, 201)
        gaps_status, gaps = c.get(f"/api/gaps?script_id={script['script_id']}")
        self.assertEqual(200, gaps_status)
        self.assertEqual(0, gaps["summary"]["required_total"])
        self.assertEqual([], gaps["gaps"])


    def test_04_reject_withdraws_evidence_and_completed_grant_is_not_reused(self) -> None:
        c = self.client
        _, narrator = c.post("/api/people", {"name": "驳回测试讲解员", "roles": ["narrator"]}, 201)
        _, transcriber = c.post("/api/people", {"name": "驳回测试听录", "roles": ["transcriber"]}, 201)
        _, script = c.post("/api/scripts", {
            "title": "校对驳回与重复授权测试",
            "paragraphs": [{
                "paragraph_key": "p_review",
                "delivery_mode": "verbatim",
                "sentences": [
                    {"occurrence_no": 1, "content": "这句后来被驳回。"},
                    {"occurrence_no": 2, "content": "这句已经完成。"},
                ],
            }],
        }, 201)
        sid_script = script["script_id"]
        rid = script["current_revision"]["revision_id"]
        _, session = c.post("/api/sessions", {
            "script_id": sid_script,
            "paragraph_key": "p_review",
            "narrator_id": narrator["person_id"],
            "transcriber_id": transcriber["person_id"],
            "start_at": "2026-12-07T08:00:00Z",
            "end_at": "2026-12-07T09:00:00Z",
        }, 201)
        sid = session["session_id"]
        _, checklist = c.post(f"/api/sessions/{sid}/continuation-list", {"revision_id": rid}, 201)

        _, event_reject = c.post(f"/api/sessions/{sid}/narration-events", {
            "checklist_id": checklist["list_id"],
            "start_at": "2026-12-07T08:01:00Z",
            "end_at": "2026-12-07T08:02:00Z",
            "sentences": [{"paragraph_key": "p_review", "occurrence_no": 1, "content": "这句后来被驳回。"}],
        }, 201)
        c.post(f"/api/proofreading/events/{event_reject['event_id']}/review", {
            "reviewer_id": transcriber["person_id"], "decision": "confirm",
        }, 200)

        _, event_done = c.post(f"/api/sessions/{sid}/narration-events", {
            "checklist_id": checklist["list_id"],
            "start_at": "2026-12-07T08:03:00Z",
            "end_at": "2026-12-07T08:04:00Z",
            "sentences": [{"paragraph_key": "p_review", "occurrence_no": 2, "content": "这句已经完成。"}],
        }, 201)
        c.post(f"/api/proofreading/events/{event_done['event_id']}/review", {
            "reviewer_id": transcriber["person_id"], "decision": "confirm",
        }, 200)

        # A stale issued checklist cannot be used to claim an already completed
        # session obligation again.
        c.post(f"/api/sessions/{sid}/narration-events", {
            "checklist_id": checklist["list_id"],
            "start_at": "2026-12-07T08:05:00Z",
            "end_at": "2026-12-07T08:06:00Z",
            "sentences": [{"paragraph_key": "p_review", "occurrence_no": 2, "content": "这句已经完成。"}],
        }, 409)

        # Rejecting the first proof withdraws its active interval from evidence.
        c.post(f"/api/proofreading/events/{event_reject['event_id']}/review", {
            "reviewer_id": transcriber["person_id"],
            "decision": "reject",
            "note": "校对发现映射错误",
        }, 200)
        _, audience = c.get(f"/api/sessions/{sid}/audience-view?revision_id={rid}")
        visible = {x["occurrence_no"]: x["spoken"] for para in audience["paragraphs"] for x in para["sentences"]}
        self.assertEqual({1: False, 2: True}, visible)

        _, gaps = c.get(f"/api/gaps?script_id={sid_script}&revision_id={rid}&session_id={sid}&scope=session")
        states = {i["occurrence_no"]: i["state"] for p in gaps["paragraphs"] for i in p["items"]}
        self.assertEqual({"1": "missing", "2": "covered"}, {str(k): v for k, v in states.items()})


    def test_05_same_session_requires_one_synchronous_transcriber_window(self) -> None:
        c = self.client
        _, narrator = c.post("/api/people", {"name": "同场讲解员", "roles": ["narrator"]}, 201)
        _, t1 = c.post("/api/people", {"name": "同场听录甲", "roles": ["transcriber"]}, 201)
        _, t2 = c.post("/api/people", {"name": "同场听录乙", "roles": ["transcriber"]}, 201)
        _, script = c.post("/api/scripts", {
            "title": "同场听录排他测试",
            "paragraphs": [{"paragraph_key": "p_one", "sentences": [{"content": "同场一句。"}]}],
        }, 201)
        _, session = c.post("/api/sessions", {
            "script_id": script["script_id"],
            "paragraph_key": "p_one",
            "narrator_id": narrator["person_id"],
            "transcriber_id": t1["person_id"],
            "start_at": "2026-12-08T08:00:00Z",
            "end_at": "2026-12-08T09:00:00Z",
        }, 201)
        sid = session["session_id"]
        status, conflict = c.post("/api/transcriber-schedules", {
            "transcriber_id": t2["person_id"],
            "session_id": sid,
            "start_at": "2026-12-08T08:30:00Z",
            "end_at": "2026-12-08T09:30:00Z",
        }, expected=409)
        self.assertEqual("session_staff_time_conflict", conflict["error"]["code"])

        _, changed = c.post(f"/api/sessions/{sid}/staff-change", {
            "role": "transcriber",
            "person_id": t2["person_id"],
            "start_at": "2026-12-08T08:30:00Z",
            "reason": "正常换人",
        }, 200)
        roles = {(a["role"], a["person_id"], a["status"]) for a in changed["assignments"]}
        self.assertIn(("transcriber", t1["person_id"], "replaced"), roles)
        self.assertIn(("transcriber", t2["person_id"], "active"), roles)


if __name__ == "__main__":
    unittest.main(verbosity=2)
