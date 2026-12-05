"""Application service implementing the narration handoff invariants."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from typing import Any

from .domain import (
    ApiError,
    diff_sentence_lists,
    evaluate_sentence_coverage,
    first_missing_order,
    identity_key,
    iso_time,
    intervals_overlap,
    new_id,
    normalize_text,
    now_iso,
    parse_time,
    ref_from_sentence_row,
    require_interval,
    sentence_ref_from_body,
)
from .storage import Database, dumps, loads

ROLE_ALIASES = {
    "narrator": {"narrator", "guide", "讲解员", "解说员", "讲师"},
    "transcriber": {"transcriber", "listener", "proofreader", "听录员", "听录", "听录人员", "校对员"},
    "editor": {"editor", "编辑", "改稿"},
    "admin": {"admin", "管理员"},
}
CANONICAL_ROLES = set(ROLE_ALIASES)


def canonical_role(role: str | None) -> str | None:
    if role is None:
        return None
    value = str(role).strip().lower()
    for canonical, aliases in ROLE_ALIASES.items():
        if value == canonical or value in {a.lower() for a in aliases}:
            return canonical
    return str(role).strip()


class Service:
    def __init__(self, db: Database) -> None:
        self.db = db
        # Local HTTP server is threaded.  Serialize use-case transactions so
        # conflict checks and writes cannot interleave between requests.
        self.op_lock = threading.RLock()

    # ------------------------------------------------------------------ helpers
    def _fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.db.lock:
            cur = self.db.conn.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def _fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.db.lock:
            cur = self.db.conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> str | None:
        with self.db.lock:
            cur = self.db.conn.execute(sql, params)
            self.db.conn.commit()
            return cur.lastrowid

    def _require(self, row: dict[str, Any] | None, code: str, message: str) -> dict[str, Any]:
        if row is None:
            raise ApiError(404, code, message)
        return row

    def require_person_role(self, person_id: str | None, role: str) -> dict[str, Any]:
        if not person_id:
            raise ApiError(400, "missing_person", f"缺少 {role} 人员 ID")
        person = self.get_person(person_id)
        roles = person.get("roles", [])
        wanted = canonical_role(role)
        normalized = {canonical_role(r) for r in roles}
        if wanted not in normalized:
            raise ApiError(
                403,
                "person_role_mismatch",
                f"人员 {person_id} 不具有 {role} 角色",
                {"person": person, "required_role": wanted},
            )
        return person

    # ------------------------------------------------------------------ people
    def create_person(self, data: dict[str, Any]) -> dict[str, Any]:
        name = data.get("name")
        if not name or not str(name).strip():
            raise ApiError(400, "missing_name", "人员姓名必填")
        raw_roles = data.get("roles")
        if raw_roles is None:
            raw_roles = [data.get("role")] if data.get("role") else []
        if isinstance(raw_roles, str):
            raw_roles = [raw_roles]
        roles = sorted({canonical_role(r) for r in raw_roles if r})
        person_id = data.get("person_id") or new_id("person")
        if self._fetch_one("SELECT person_id FROM people WHERE person_id=?", (person_id,)):
            raise ApiError(409, "person_exists", f"人员 ID 已存在: {person_id}")
        self._execute(
            "INSERT INTO people(person_id,name,roles_json,created_at) VALUES(?,?,?,?)",
            (person_id, str(name).strip(), dumps(roles), now_iso()),
        )
        return self.get_person(person_id)

    def get_person(self, person_id: str) -> dict[str, Any]:
        row = self._fetch_one("SELECT * FROM people WHERE person_id=?", (person_id,))
        self._require(row, "person_not_found", f"人员不存在: {person_id}")
        row["roles"] = loads(row.pop("roles_json", "[]"), [])
        return row

    def list_people(self, role: str | None = None) -> list[dict[str, Any]]:
        rows = self._fetch_all("SELECT * FROM people ORDER BY created_at")
        result = []
        wanted = canonical_role(role) if role else None
        for row in rows:
            row["roles"] = loads(row.pop("roles_json", "[]"), [])
            if wanted is None or wanted in {canonical_role(r) for r in row["roles"]}:
                result.append(row)
        return result

    # ------------------------------------------------------------------ scripts
    def create_script(self, data: dict[str, Any]) -> dict[str, Any]:
        title = data.get("title") or data.get("name")
        if not title or not str(title).strip():
            raise ApiError(400, "missing_title", "讲稿/展览标题必填")
        script_id = data.get("script_id") or new_id("script")
        if self._fetch_one("SELECT script_id FROM scripts WHERE script_id=?", (script_id,)):
            raise ApiError(409, "script_exists", f"讲稿 ID 已存在: {script_id}")
        self._execute(
            "INSERT INTO scripts(script_id,title,current_revision_id,created_at) VALUES(?,?,?,?)",
            (script_id, str(title).strip(), None, now_iso()),
        )
        revision_data = data.get("revision")
        if not isinstance(revision_data, dict):
            revision_data = data if data.get("paragraphs") or data.get("sections") else {}
        if revision_data:
            self.create_revision(script_id, revision_data)
        return self.get_script(script_id)

    def list_scripts(self) -> list[dict[str, Any]]:
        rows = self._fetch_all(
            """
            SELECT s.*, r.version AS current_version
            FROM scripts s LEFT JOIN script_revisions r ON r.revision_id=s.current_revision_id
            ORDER BY s.created_at
            """
        )
        return rows

    def get_script(self, script_id: str) -> dict[str, Any]:
        row = self._fetch_one("SELECT * FROM scripts WHERE script_id=?", (script_id,))
        self._require(row, "script_not_found", f"讲稿不存在: {script_id}")
        row["current_revision"] = self.get_revision(row["current_revision_id"]) if row.get("current_revision_id") else None
        row["handovers"] = self._fetch_all(
            "SELECT * FROM handovers WHERE script_id=? ORDER BY created_at", (script_id,)
        )
        return row

    def create_revision(self, script_id: str, data: dict[str, Any]) -> dict[str, Any]:
        script = self._fetch_one("SELECT * FROM scripts WHERE script_id=?", (script_id,))
        self._require(script, "script_not_found", f"讲稿不存在: {script_id}")
        paragraphs = data.get("paragraphs") or data.get("sections") or []
        if not isinstance(paragraphs, list) or not paragraphs:
            raise ApiError(400, "missing_paragraphs", "修订稿必须包含至少一个段落 paragraphs")

        with self.db.lock:
            last = self._fetch_one_locked(
                "SELECT COALESCE(MAX(version),0) AS v FROM script_revisions WHERE script_id=?",
                (script_id,),
            )
            version = int(data.get("version") or (last["v"] + 1))
            revision_id = data.get("revision_id") or new_id("rev")
            if self._fetch_one_locked("SELECT 1 FROM script_revisions WHERE revision_id=?", (revision_id,)):
                raise ApiError(409, "revision_exists", f"修订版 ID 已存在: {revision_id}")
            try:
                self.db.conn.execute(
                    """
                    INSERT INTO script_revisions(revision_id,script_id,version,note,payload_json,created_at)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (revision_id, script_id, version, data.get("note"), dumps(data), now_iso()),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(409, "revision_version_conflict", f"版本号已存在: v{version}") from exc

            for p_index, raw_p in enumerate(paragraphs):
                if not isinstance(raw_p, dict):
                    raise ApiError(400, "invalid_paragraph", f"第 {p_index + 1} 段格式无效")
                pkey = str(raw_p.get("paragraph_key") or raw_p.get("key") or f"p{p_index + 1}")
                mode = canonical_delivery_mode(
                    raw_p.get("delivery_mode") or raw_p.get("mode") or
                    ("summary" if raw_p.get("summarizable") else "verbatim")
                )
                paragraph_id = new_id("para")
                self.db.conn.execute(
                    """
                    INSERT INTO paragraphs(paragraph_id,revision_id,paragraph_key,position,title,delivery_mode)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (
                        paragraph_id, revision_id, pkey, p_index,
                        raw_p.get("title"), mode,
                    ),
                )
                raw_sentences = raw_p.get("sentences") or raw_p.get("items") or []
                if isinstance(raw_sentences, str):
                    raw_sentences = [{"content": raw_sentences}]
                if not isinstance(raw_sentences, list):
                    raise ApiError(400, "invalid_sentences", f"段落 {pkey} 的 sentences 必须是数组")
                for s_index, raw_s in enumerate(raw_sentences):
                    if isinstance(raw_s, str):
                        raw_s = {"content": raw_s}
                    if not isinstance(raw_s, dict):
                        raise ApiError(400, "invalid_sentence", f"段落 {pkey} 第 {s_index + 1} 句格式无效")
                    content = raw_s.get("content") or raw_s.get("text") or raw_s.get("sentence")
                    if content is None or not str(content).strip():
                        raise ApiError(400, "missing_sentence_content", f"段落 {pkey} 第 {s_index + 1} 句缺少内容")
                    occurrence = raw_s.get(
                        "occurrence_no", raw_s.get("occurrence", raw_s.get("index", s_index + 1))
                    )
                    try:
                        occurrence_no = int(occurrence)
                    except (TypeError, ValueError) as exc:
                        raise ApiError(400, "invalid_occurrence", "出现编号必须是整数") from exc
                    if raw_s.get("requirement"):
                        requirement = canonical_requirement(raw_s["requirement"])
                    elif raw_s.get("required") is False:
                        requirement = "summary"
                    else:
                        requirement = "verbatim" if mode == "verbatim" else "summary"
                    sentence_id = raw_s.get("sentence_id") or new_id("sent")
                    content_norm = normalize_text(content)
                    try:
                        self.db.conn.execute(
                            """
                            INSERT INTO sentences(
                                sentence_id,revision_id,paragraph_key,position,occurrence_no,
                                content,content_norm,requirement
                            ) VALUES(?,?,?,?,?,?,?,?)
                            """,
                            (
                                sentence_id, revision_id, pkey, s_index, occurrence_no,
                                str(content), content_norm, requirement,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ApiError(
                            409,
                            "duplicate_occurrence",
                            f"修订版 {revision_id} 段落 {pkey} 内出现编号 {occurrence_no} 重复",
                        ) from exc
            self.db.conn.execute(
                "UPDATE scripts SET current_revision_id=? WHERE script_id=?",
                (revision_id, script_id),
            )
            self.db.conn.commit()
        return self.get_revision(revision_id)

    def _fetch_one_locked(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        cur = self.db.conn.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def get_revision(self, revision_id: str | None) -> dict[str, Any] | None:
        if not revision_id:
            return None
        rev = self._fetch_one("SELECT * FROM script_revisions WHERE revision_id=?", (revision_id,))
        self._require(rev, "revision_not_found", f"讲稿修订版不存在: {revision_id}")
        rev["payload"] = loads(rev.pop("payload_json", "{}"), {})
        paragraphs = self._fetch_all(
            "SELECT * FROM paragraphs WHERE revision_id=? ORDER BY position", (revision_id,)
        )
        sentences = self._fetch_all(
            "SELECT * FROM sentences WHERE revision_id=? ORDER BY paragraph_key, position",
            (revision_id,),
        )
        by_paragraph: dict[str, list[dict[str, Any]]] = {}
        for sentence in sentences:
            by_paragraph.setdefault(sentence["paragraph_key"], []).append(sentence)
        for paragraph in paragraphs:
            paragraph["sentences"] = by_paragraph.get(paragraph["paragraph_key"], [])
        rev["paragraphs"] = paragraphs
        return rev

    def head_revision(self, script_id: str) -> dict[str, Any]:
        script = self._fetch_one("SELECT current_revision_id FROM scripts WHERE script_id=?", (script_id,))
        self._require(script, "script_not_found", f"讲稿不存在: {script_id}")
        if script["current_revision_id"]:
            return self.get_revision(script["current_revision_id"])  # type: ignore[return-value]
        row = self._fetch_one(
            "SELECT revision_id FROM script_revisions WHERE script_id=? ORDER BY version DESC LIMIT 1",
            (script_id,),
        )
        self._require(row, "revision_not_found", f"讲稿 {script_id} 还没有修订版")
        return self.get_revision(row["revision_id"])  # type: ignore[return-value]

    def _resolve_sentence(self, revision_id: str, ref: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(ref, dict):
            raise ApiError(400, "invalid_sentence_ref", "句子引用必须是对象")
        sid = ref.get("sentence_id") or ref.get("id")
        if sid:
            row = self._fetch_one(
                "SELECT * FROM sentences WHERE sentence_id=? AND revision_id=?",
                (sid, revision_id),
            )
            if row:
                return row
        paragraph_key = ref.get("paragraph_key") or ref.get("paragraph")
        occurrence = ref.get("occurrence_no", ref.get("occurrence", ref.get("index")))
        content = ref.get("content") or ref.get("text") or ref.get("sentence")
        if not paragraph_key or occurrence is None or content is None:
            raise ApiError(
                400,
                "unresolved_sentence_ref",
                "句子引用需要 sentence_id，或 paragraph_key+occurrence_no+content",
                {"ref": ref},
            )
        try:
            occ = int(occurrence)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "invalid_occurrence", "出现编号必须是整数") from exc
        row = self._fetch_one(
            """
            SELECT * FROM sentences
            WHERE revision_id=? AND paragraph_key=? AND occurrence_no=? AND content_norm=?
            """,
            (revision_id, str(paragraph_key), occ, normalize_text(content)),
        )
        if not row:
            raise ApiError(
                404,
                "source_sentence_not_found",
                "在指定修订版中找不到 (段落, 出现编号, 指定内容) 对应的原句",
                {"revision_id": revision_id, "ref": {
                    "paragraph_key": str(paragraph_key),
                    "occurrence_no": occ,
                    "content": str(content),
                }},
            )
        return row

    # ------------------------------------------------------------------ handovers
    def create_handover(self, data: dict[str, Any]) -> dict[str, Any]:
        script_id = data.get("script_id")
        script = self._fetch_one("SELECT * FROM scripts WHERE script_id=?", (script_id,))
        self._require(script, "script_not_found", f"讲稿不存在: {script_id}")
        paragraph_key = data.get("paragraph_key") or data.get("segment_key")
        if not paragraph_key:
            raise ApiError(400, "missing_paragraph_key", "接续任务必须指定段落/片段 paragraph_key")
        revision_id = data.get("revision_id") or script["current_revision_id"]
        revision = self.get_revision(revision_id)
        assert revision is not None
        if not any(p["paragraph_key"] == paragraph_key for p in revision["paragraphs"]):
            raise ApiError(404, "paragraph_not_found", f"修订版中没有段落 {paragraph_key}")
        handover_id = data.get("handover_id") or new_id("handover")
        self._execute(
            """
            INSERT INTO handovers(handover_id,script_id,paragraph_key,title,status,created_at)
            VALUES(?,?,?,?,?,?)
            """,
            (
                handover_id, script_id, str(paragraph_key),
                data.get("title") or f"段落 {paragraph_key} 接续",
                data.get("status", "active"), now_iso(),
            ),
        )
        specs = data.get("sessions") or data.get("shifts") or []
        if isinstance(specs, dict):
            specs = [specs]
        sessions = []
        for index, spec in enumerate(specs):
            if not isinstance(spec, dict):
                raise ApiError(400, "invalid_session_spec", "sessions/shifts 必须是对象数组")
            session_data = dict(spec)
            session_data.update({
                "handover_id": handover_id,
                "script_id": script_id,
                "paragraph_key": paragraph_key,
                "revision_id": session_data.get("revision_id") or revision_id,
                "shift_index": session_data.get("shift_index") or index + 1,
            })
            sessions.append(self.create_session(session_data))
        return self.get_handover(handover_id)

    def list_handovers(self, script_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM handovers"
        params: tuple[Any, ...] = ()
        if script_id:
            sql += " WHERE script_id=?"
            params = (script_id,)
        sql += " ORDER BY created_at"
        return self._fetch_all(sql, params)

    def get_handover(self, handover_id: str) -> dict[str, Any]:
        row = self._fetch_one("SELECT * FROM handovers WHERE handover_id=?", (handover_id,))
        self._require(row, "handover_not_found", f"接续任务不存在: {handover_id}")
        row["sessions"] = self.list_sessions(handover_id=handover_id)
        return row

    # ------------------------------------------------------------------ sessions
    def create_session(self, data: dict[str, Any]) -> dict[str, Any]:
        script_id = data.get("script_id")
        script = self._fetch_one("SELECT * FROM scripts WHERE script_id=?", (script_id,))
        self._require(script, "script_not_found", f"讲稿不存在: {script_id}")
        revision_id = data.get("revision_id") or script["current_revision_id"]
        revision = self.get_revision(revision_id)
        self._require(revision, "revision_not_found", "场次绑定的讲稿修订版不存在")
        paragraph_key = data.get("paragraph_key") or data.get("segment_key")
        if paragraph_key and not any(p["paragraph_key"] == paragraph_key for p in revision["paragraphs"]):
            raise ApiError(404, "paragraph_not_found", f"修订版中没有段落 {paragraph_key}")
        handover_id = data.get("handover_id")
        if handover_id and not self._fetch_one("SELECT 1 FROM handovers WHERE handover_id=?", (handover_id,)):
            raise ApiError(404, "handover_not_found", f"接续任务不存在: {handover_id}")
        narrator_id = data.get("narrator_id")
        if narrator_id:
            self.require_person_role(narrator_id, "narrator")
        transcriber_id = data.get("transcriber_id")
        if transcriber_id:
            self.require_person_role(transcriber_id, "transcriber")

        start = parse_time(data.get("start_at") or data.get("planned_start_at"), "start_at", required=False)
        end = parse_time(data.get("end_at") or data.get("planned_end_at"), "end_at", required=False)
        if start and end and end <= start:
            raise ApiError(400, "invalid_interval", "场次结束时间必须晚于开始时间")

        session_id = data.get("session_id") or new_id("session")
        shift_index = int(data.get("shift_index") or 1)
        now = now_iso()
        self._execute(
            """
            INSERT INTO sessions(
                session_id,handover_id,script_id,paragraph_key,shift_index,narrator_id,
                revision_id,status,planned_start_at,planned_end_at,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                session_id, handover_id, script_id, paragraph_key, shift_index, narrator_id,
                revision_id, data.get("status", "scheduled"),
                iso_time(start), iso_time(end), now, now,
            ),
        )
        if narrator_id and start:
            self._insert_assignment(
                session_id, narrator_id, "narrator", start, end,
                data.get("narrator_reason") or "场次讲解员派班",
            )
        if transcriber_id and start:
            self.create_assignment({
                "session_id": session_id,
                "person_id": transcriber_id,
                "role": "transcriber",
                "start_at": iso_time(start),
                "end_at": iso_time(end) if end else data.get("end_at"),
                "reason": data.get("transcriber_reason") or "同步听录派班",
            })
        return self.get_session(session_id)

    def list_sessions(
        self,
        script_id: str | None = None,
        handover_id: str | None = None,
        paragraph_key: str | None = None,
        narrator_id: str | None = None,
        transcriber_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT DISTINCT s.* FROM sessions s"
        params: list[Any] = []
        where = []
        if transcriber_id:
            sql += " JOIN staff_assignments a ON a.session_id=s.session_id AND a.role='transcriber'"
            where.append("a.person_id=?")
            params.append(transcriber_id)
        if script_id:
            where.append("s.script_id=?")
            params.append(script_id)
        if handover_id:
            where.append("s.handover_id=?")
            params.append(handover_id)
        if paragraph_key:
            where.append("s.paragraph_key=?")
            params.append(paragraph_key)
        if narrator_id:
            where.append("s.narrator_id=?")
            params.append(narrator_id)
        if status:
            where.append("s.status=?")
            params.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY s.planned_start_at IS NULL, s.planned_start_at, s.created_at"
        rows = self._fetch_all(sql, tuple(params))
        for row in rows:
            row["narrator"] = self._safe_person(row.get("narrator_id"))
        return rows

    def _safe_person(self, person_id: str | None) -> dict[str, Any] | None:
        if not person_id:
            return None
        row = self._fetch_one("SELECT person_id,name,roles_json FROM people WHERE person_id=?", (person_id,))
        if not row:
            return None
        row["roles"] = loads(row.pop("roles_json", "[]"), [])
        return row

    def get_session(self, session_id: str) -> dict[str, Any]:
        row = self._fetch_one("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        self._require(row, "session_not_found", f"讲解场次不存在: {session_id}")
        row["narrator"] = self._safe_person(row.get("narrator_id"))
        row["assignments"] = self.list_assignments(session_id=session_id)
        row["narration_events"] = self.list_narration_events(session_id=session_id)
        row["verification_intervals"] = self.list_verifications(session_id=session_id)
        latest_list = self._fetch_one(
            "SELECT list_id FROM continuation_lists WHERE session_id=? ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        )
        row["latest_continuation_list_id"] = latest_list["list_id"] if latest_list else None
        return row

    def update_session_status(self, session_id: str, status: str) -> dict[str, Any]:
        session = self.get_session(session_id)
        now = now_iso()
        fields = ["status=?", "updated_at=?"]
        params: list[Any] = [status, now]
        if status == "live":
            fields.append("actual_start_at=COALESCE(actual_start_at,?)")
            params.append(now)
        if status in ("ended", "cancelled"):
            fields.append("actual_end_at=COALESCE(actual_end_at,?)")
            params.append(now)
        params.append(session_id)
        self._execute(f"UPDATE sessions SET {', '.join(fields)} WHERE session_id=?", tuple(params))
        return self.get_session(session_id)

    # ------------------------------------------------------------------ staff
    def list_assignments(
        self,
        session_id: str | None = None,
        person_id: str | None = None,
        role: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT a.*, p.name AS person_name, p.roles_json AS person_roles_json,
                   s.script_id, s.paragraph_key
            FROM staff_assignments a
            LEFT JOIN people p ON p.person_id=a.person_id
            LEFT JOIN sessions s ON s.session_id=a.session_id
            WHERE 1=1
        """
        params: list[Any] = []
        if session_id:
            sql += " AND a.session_id=?"
            params.append(session_id)
        if person_id:
            sql += " AND a.person_id=?"
            params.append(person_id)
        if role:
            sql += " AND a.role=?"
            params.append(canonical_role(role))
        if active_only:
            sql += " AND a.status='active'"
        sql += " ORDER BY a.start_at"
        rows = self._fetch_all(sql, tuple(params))
        for row in rows:
            roles = loads(row.pop("person_roles_json", "[]"), [])
            row["person_roles"] = roles
        return rows

    def _insert_assignment(
        self,
        session_id: str,
        person_id: str,
        role: str,
        start: datetime,
        end: datetime | None,
        reason: str | None,
        status: str = "active",
    ) -> str:
        assignment_id = new_id("assign")
        self._execute(
            """
            INSERT INTO staff_assignments(
                assignment_id,session_id,person_id,role,start_at,end_at,status,reason,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                assignment_id, session_id, person_id, role,
                iso_time(start), iso_time(end), status, reason, now_iso(),
            ),
        )
        return assignment_id

    def create_assignment(self, data: dict[str, Any]) -> dict[str, Any]:
        session_id = data.get("session_id")
        session = self.get_session(session_id)  # validates
        person_id = data.get("person_id") or data.get("transcriber_id") or data.get("reviewer_id")
        role = canonical_role(data.get("role") or "transcriber")
        person = self.require_person_role(person_id, role)
        start = parse_time(data.get("start_at"), "start_at")
        end = parse_time(data.get("end_at"), "end_at", required=False)
        if end and end <= start:
            raise ApiError(400, "invalid_interval", "派班结束时间必须晚于开始时间")
        self._assert_session_role_conflict(session_id, role, start, end)
        if role == "transcriber":
            self._assert_transcriber_assignment_conflict(person_id, start, end)
            self._assert_transcriber_verification_conflict(person_id, start, end)
        assignment_id = self._insert_assignment(
            session_id, person_id, role, start, end, data.get("reason")
        )
        return self.get_assignment(assignment_id)

    def get_assignment(self, assignment_id: str) -> dict[str, Any]:
        row = self._fetch_one(
            """
            SELECT a.*, p.name AS person_name, p.roles_json AS person_roles_json
            FROM staff_assignments a LEFT JOIN people p ON p.person_id=a.person_id
            WHERE a.assignment_id=?
            """,
            (assignment_id,),
        )
        self._require(row, "assignment_not_found", f"派班记录不存在: {assignment_id}")
        row["person_roles"] = loads(row.pop("person_roles_json", "[]"), [])
        return row

    def _assert_session_role_conflict(
        self,
        session_id: str,
        role: str,
        start: datetime,
        end: datetime | None,
        exclude_assignment_id: str | None = None,
    ) -> None:
        """A session has at most one active staff member of a role at a time."""
        rows = self._fetch_all(
            """
            SELECT * FROM staff_assignments
            WHERE session_id=? AND role=? AND status!='cancelled'
            """,
            (session_id, role),
        )
        for row in rows:
            if exclude_assignment_id and row["assignment_id"] == exclude_assignment_id:
                continue
            other_start = parse_time(row["start_at"], "assignment.start_at")
            other_end = parse_time(row["end_at"], "assignment.end_at", required=False)
            if intervals_overlap(start, end, other_start, other_end):
                raise ApiError(
                    409,
                    "session_staff_time_conflict",
                    "同一场次同一角色在该时间窗已有派班；手动换人会先关闭旧派班",
                    {
                        "session_id": session_id,
                        "role": role,
                        "requested": {"start_at": iso_time(start), "end_at": iso_time(end)},
                        "conflicting_assignment": {
                            "assignment_id": row["assignment_id"],
                            "person_id": row["person_id"],
                            "start_at": row["start_at"],
                            "end_at": row["end_at"],
                            "status": row["status"],
                        },
                    },
                )

    def _assert_transcriber_assignment_conflict(
        self,
        transcriber_id: str,
        start: datetime,
        end: datetime | None,
        exclude_assignment_id: str | None = None,
    ) -> None:
        rows = self._fetch_all(
            """
            SELECT * FROM staff_assignments
            WHERE person_id=? AND role='transcriber' AND status!='cancelled'
            """,
            (transcriber_id,),
        )
        for row in rows:
            if exclude_assignment_id and row["assignment_id"] == exclude_assignment_id:
                continue
            other_start = parse_time(row["start_at"], "assignment.start_at")
            other_end = parse_time(row["end_at"], "assignment.end_at", required=False)
            if intervals_overlap(start, end, other_start, other_end):
                raise ApiError(
                    409,
                    "transcriber_schedule_conflict",
                    "同一听录员的派班时间窗重叠；同一真实分钟不能同时派到两处",
                    {
                        "transcriber_id": transcriber_id,
                        "requested": {"start_at": iso_time(start), "end_at": iso_time(end)},
                        "conflicting_assignment": {
                            "assignment_id": row["assignment_id"],
                            "session_id": row["session_id"],
                            "start_at": row["start_at"],
                            "end_at": row["end_at"],
                            "status": row["status"],
                        },
                    },
                )

    def _assert_transcriber_verification_conflict(
        self,
        transcriber_id: str,
        start: datetime,
        end: datetime | None,
        exclude_interval_id: str | None = None,
    ) -> None:
        rows = self._fetch_all(
            """
            SELECT * FROM verification_intervals
            WHERE transcriber_id=? AND status='confirmed'
            """,
            (transcriber_id,),
        )
        for row in rows:
            if exclude_interval_id and row["interval_id"] == exclude_interval_id:
                continue
            other_start = parse_time(row["start_at"], "verification.start_at")
            other_end = parse_time(row["end_at"], "verification.end_at")
            if intervals_overlap(start, end, other_start, other_end):
                raise ApiError(
                    409,
                    "transcriber_verification_conflict",
                    "同一听录员已在重叠真实时间窗证实另一场讲解；不能同时证实两处",
                    {
                        "transcriber_id": transcriber_id,
                        "requested": {"start_at": iso_time(start), "end_at": iso_time(end)},
                        "conflicting_interval": {
                            "interval_id": row["interval_id"],
                            "session_id": row["session_id"],
                            "start_at": row["start_at"],
                            "end_at": row["end_at"],
                        },
                    },
                )

    def staff_change(self, session_id: str, data: dict[str, Any]) -> dict[str, Any]:
        session = self.get_session(session_id)
        role = canonical_role(data.get("role") or "narrator")
        person_id = data.get("person_id")
        self.require_person_role(person_id, role)
        change_at = parse_time(data.get("start_at") or data.get("effective_at") or now_iso(), "start_at")
        new_end = parse_time(data.get("end_at"), "end_at", required=False)
        if new_end is None and role == "transcriber":
            new_end = parse_time(session.get("planned_end_at"), "planned_end_at", required=False)
        if new_end and new_end <= change_at:
            raise ApiError(400, "invalid_interval", "新人结束时间必须晚于换人生效时间")

        with self.db.lock:
            current = self._fetch_one_locked(
                """
                SELECT * FROM staff_assignments
                WHERE session_id=? AND role=? AND status='active'
                ORDER BY start_at DESC LIMIT 1
                """,
                (session_id, role),
            )
            if current:
                old_start = parse_time(current["start_at"], "assignment.start_at")
                if change_at < old_start:
                    raise ApiError(
                        400,
                        "staff_change_before_assignment_start",
                        "换人生效时间不能早于当前派班开始时间",
                        {"current_assignment_id": current["assignment_id"], "start_at": current["start_at"]},
                    )
                self.db.conn.execute(
                    "UPDATE staff_assignments SET end_at=?, status='replaced' WHERE assignment_id=?",
                    (iso_time(change_at), current["assignment_id"]),
                )

            # The old active assignment was closed above.  Re-check same-session
            # role overlap and the transcriber's global real-minute conflicts.
            self._assert_session_role_conflict(session_id, role, change_at, new_end)
            if role == "transcriber":
                self._assert_transcriber_assignment_conflict(person_id, change_at, new_end)
                self._assert_transcriber_verification_conflict(person_id, change_at, new_end)
            self._insert_assignment(
                session_id,
                person_id,
                role,
                change_at,
                new_end,
                data.get("reason") or "手动换人",
            )
            self.db.conn.commit()
        return self.get_session(session_id)

    # ------------------------------------------------------------------ coverage
    def _scope_session_ids(
        self,
        session: dict[str, Any] | None,
        scope: str,
        script_id: str | None = None,
        paragraph_key: str | None = None,
    ) -> list[str]:
        if scope == "session":
            if not session or not session.get("session_id"):
                raise ApiError(400, "missing_session", "session 作用域需要 session_id")
            return [session["session_id"]]
        if scope == "handover":
            handover_id = (session or {}).get("handover_id") or (session or {}).get("handover_id")
            if not handover_id:
                raise ApiError(400, "missing_handover", "handover 作用域需要 handover_id")
            rows = self._fetch_all("SELECT session_id FROM sessions WHERE handover_id=? ORDER BY shift_index", (handover_id,))
            return [r["session_id"] for r in rows]
        if scope == "script":
            if not script_id:
                raise ApiError(400, "missing_script", "script 作用域需要 script_id")
            sql = "SELECT session_id FROM sessions WHERE script_id=?"
            params: list[Any] = [script_id]
            if paragraph_key:
                sql += " AND paragraph_key=?"
                params.append(paragraph_key)
            rows = self._fetch_all(sql, tuple(params))
            return [r["session_id"] for r in rows]
        raise ApiError(400, "invalid_scope", f"未知覆盖范围: {scope}")

    def _confirmed_evidence(self, session_ids: list[str]) -> list[dict[str, Any]]:
        if not session_ids:
            return []
        marks = ",".join("?" for _ in session_ids)
        return self._fetch_all(
            f"""
            SELECT l.link_id,l.interval_id,l.session_id,l.revision_id,l.sentence_id,
                   l.paragraph_key,l.occurrence_no,l.content,l.content_norm,l.coverage,l.fragment,
                   v.start_at,v.end_at,v.transcriber_id,v.status AS verification_status
            FROM verified_links l
            JOIN verification_intervals v ON v.interval_id=l.interval_id
            WHERE l.session_id IN ({marks}) AND v.status='confirmed'
            """,
            tuple(session_ids),
        )

    def _accepted_mappings(self, revision_id: str, session_ids: list[str]) -> list[dict[str, Any]]:
        if not session_ids:
            return []
        marks = ",".join("?" for _ in session_ids)
        return self._fetch_all(
            f"""
            SELECT m.*, p.status AS proof_status, p.session_id AS proof_session_id
            FROM equivalence_mappings m
            JOIN equivalence_proofs p ON p.proof_id=m.proof_id
            WHERE m.target_revision_id=? AND p.status='accepted'
              AND p.session_id IN ({marks})
            """,
            (revision_id, *session_ids),
        )

    def build_checklist(
        self,
        session: dict[str, Any],
        revision: dict[str, Any],
        scope: str = "session",
        include_reuse: bool = False,
    ) -> dict[str, Any]:
        session_id = session.get("session_id")
        handover_id = session.get("handover_id")
        effective_scope = scope
        if scope == "handover" and not handover_id:
            effective_scope = "session"
        scope_ids = self._scope_session_ids(
            session, effective_scope, script_id=session.get("script_id"), paragraph_key=session.get("paragraph_key")
        )
        evidence_scope = self._confirmed_evidence(scope_ids)
        mappings_scope = self._accepted_mappings(revision["revision_id"], scope_ids)

        session_ids = [session_id] if session_id else []
        evidence_session = self._confirmed_evidence(session_ids)
        mappings_session = self._accepted_mappings(revision["revision_id"], session_ids)

        items: list[dict[str, Any]] = []
        global_order = 0
        for paragraph in revision["paragraphs"]:
            for sentence in paragraph["sentences"]:
                global_order += 1
                required = sentence.get("requirement", "verbatim") == "verbatim"
                base = {
                    "order": global_order,
                    "paragraph_key": paragraph["paragraph_key"],
                    "paragraph_title": paragraph.get("title"),
                    "delivery_mode": paragraph.get("delivery_mode", "verbatim"),
                    "sentence_id": sentence["sentence_id"],
                    "position": int(sentence["position"]),
                    "occurrence_no": int(sentence["occurrence_no"]),
                    "content": sentence["content"],
                    "content_key": sentence["content_norm"],
                    "requirement": sentence.get("requirement", "verbatim"),
                    "required": required,
                    "identity": {
                        "paragraph_key": paragraph["paragraph_key"],
                        "occurrence_no": int(sentence["occurrence_no"]),
                        "content": sentence["content"],
                    },
                }
                if not required:
                    base.update({
                        "state": "summarizable",
                        "session_state": "summarizable",
                        "segment_state": "summarizable",
                        "session_coverage": None,
                        "segment_coverage": None,
                        "authorization": "not_a_verbatim_obligation",
                        "grant_kind": None,
                        "authorization_id": None,
                    })
                    items.append(base)
                    continue

                target_mappings_session = [
                    m for m in mappings_session if m["target_sentence_id"] == sentence["sentence_id"]
                ]
                target_mappings_scope = [
                    m for m in mappings_scope if m["target_sentence_id"] == sentence["sentence_id"]
                ]
                session_cov = evaluate_sentence_coverage(sentence, evidence_session, target_mappings_session)
                scope_cov = evaluate_sentence_coverage(sentence, evidence_scope, target_mappings_scope)
                # "segment" is the cross-session aggregate used by handover and
                # script-wide gap views; for a session scope it is the session.
                segment_cov = scope_cov
                primary_cov = scope_cov if effective_scope in ("handover", "script") else session_cov

                session_done = session_cov.state == "covered"
                segment_done = segment_cov.state == "covered"
                if session_done:
                    authorization = "already_completed_in_session"
                    grant_kind = "completed"
                    auth_id = None
                elif effective_scope == "handover" and segment_done and not include_reuse:
                    authorization = "not_in_continuation"
                    grant_kind = "already_covered_in_segment"
                    auth_id = None
                else:
                    authorization = "granted"
                    if session_cov.state == "partial":
                        grant_kind = "supplement_partial"
                    elif effective_scope in ("handover", "script") and segment_done:
                        grant_kind = "reuse"
                    else:
                        grant_kind = "continuation"
                    auth_id = new_id("auth")

                base.update({
                    "state": primary_cov.state,
                    "coverage": primary_cov.to_dict(),
                    "session_state": session_cov.state,
                    "segment_state": segment_cov.state,
                    "session_coverage": session_cov.to_dict(),
                    "segment_coverage": segment_cov.to_dict(),
                    "authorization": authorization,
                    "grant_kind": grant_kind,
                    "authorization_id": auth_id,
                })
                items.append(base)

        required_items = [i for i in items if i["required"]]
        resume_primary = first_missing_order(required_items)
        resume_session = next((i for i in required_items if i["session_state"] != "covered"), None)
        resume_segment = next((i for i in required_items if i["segment_state"] != "covered"), None)
        counts = {
            "total": len(required_items),
            "covered": sum(i["state"] == "covered" for i in required_items),
            "partial": sum(i["state"] == "partial" for i in required_items),
            "missing": sum(i["state"] == "missing" for i in required_items),
            "session_covered": sum(i["session_state"] == "covered" for i in required_items),
            "segment_covered": sum(i["segment_state"] == "covered" for i in required_items),
            "granted": sum(i["authorization"] == "granted" for i in required_items),
        }
        return {
            "session_id": session_id,
            "handover_id": handover_id,
            "revision_id": revision["revision_id"],
            "revision_version": revision["version"],
            "scope": effective_scope,
            "include_reuse": include_reuse,
            "items": items,
            "required_items": required_items,
            "counts": counts,
            "resume_from": resume_primary,
            "session_resume_from": resume_session,
            "handover_resume_from": resume_segment,
        }

    # ------------------------------------------------------------------ lists
    def issue_continuation_list(self, session_id: str, data: dict[str, Any]) -> dict[str, Any]:
        session = self.get_session(session_id)
        requested_revision = data.get("revision_id") or session.get("revision_id")
        revision = self.get_revision(requested_revision)
        self._require(revision, "revision_not_found", "指定的讲稿修订版不存在")
        scope = data.get("scope") or ("handover" if session.get("handover_id") else "session")
        include_reuse = bool(data.get("include_reuse", False))
        checklist = self.build_checklist(session, revision, scope=scope, include_reuse=include_reuse)

        list_id = new_id("clist")
        now = now_iso()
        summary = {
            "counts": checklist["counts"],
            "scope": checklist["scope"],
            "resume_sentence_id": (checklist["resume_from"] or {}).get("sentence_id"),
        }
        self._execute(
            """
            INSERT INTO continuation_lists(list_id,session_id,revision_id,scope,include_reuse,resume_json,summary_json,created_at)
            VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                list_id, session_id, revision["revision_id"], checklist["scope"],
                1 if include_reuse else 0,
                dumps(checklist["resume_from"]), dumps(summary), now,
            ),
        )
        for item in checklist["items"]:
            item_id = new_id("citem")
            self._execute(
                """
                INSERT INTO continuation_items(
                    item_id,list_id,session_id,revision_id,paragraph_key,occurrence_no,content_norm,
                    content,state,segment_state,granted,grant_kind,authorization_id,detail_json,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item_id, list_id, session_id, revision["revision_id"],
                    item["paragraph_key"], item["occurrence_no"], item["content_key"],
                    item["content"], item["state"], item["segment_state"],
                    1 if item["authorization"] == "granted" else 0,
                    item.get("grant_kind"), item.get("authorization_id"),
                    dumps(item), now,
                ),
            )
        self._execute(
            "UPDATE sessions SET revision_id=?, updated_at=? WHERE session_id=?",
            (revision["revision_id"], now, session_id),
        )
        return self.get_continuation_list(list_id)

    def get_continuation_list(self, list_id: str) -> dict[str, Any]:
        row = self._fetch_one("SELECT * FROM continuation_lists WHERE list_id=?", (list_id,))
        self._require(row, "continuation_list_not_found", f"接续清单不存在: {list_id}")
        items_rows = self._fetch_all(
            "SELECT detail_json FROM continuation_items WHERE list_id=? ORDER BY rowid", (list_id,)
        )
        items = [loads(r["detail_json"], {}) for r in items_rows]
        row["items"] = items
        row["summary"] = loads(row.pop("summary_json", "{}"), {})
        row["resume_from"] = loads(row.pop("resume_json", None), None)
        row["issued"] = True
        return row

    def latest_continuation_list(self, session_id: str) -> dict[str, Any] | None:
        row = self._fetch_one(
            "SELECT list_id FROM continuation_lists WHERE session_id=? ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        )
        return self.get_continuation_list(row["list_id"]) if row else None

    def resume_guidance(self, session_id: str, revision_id: str | None = None) -> dict[str, Any]:
        session = self.get_session(session_id)
        target_revision_id = revision_id or self._fetch_one(
            "SELECT current_revision_id AS rid FROM scripts WHERE script_id=?",
            (session["script_id"],),
        )["rid"]
        target = self.get_revision(target_revision_id)
        self._require(target, "revision_not_found", "目标讲稿修订版不存在")
        old_revision = self.get_revision(session.get("revision_id")) if session.get("revision_id") else None
        checklist = self.build_checklist(session, target, scope="session", include_reuse=True)
        diff = None
        revision_changed = bool(old_revision and old_revision["revision_id"] != target["revision_id"])
        if revision_changed and old_revision:
            old_sentences = [s for p in old_revision["paragraphs"] for s in p["sentences"]]
            new_sentences = [s for p in target["paragraphs"] for s in p["sentences"]]
            diff = diff_sentence_lists(old_sentences, new_sentences)
        instructions = [
            "只允许把已经由同场同步听录员证实的区间显示为已讲；讲解员自报不等于已讲。",
        ]
        if revision_changed:
            instructions.extend([
                f"讲稿已从 v{old_revision['version'] if old_revision else '?'} 翻到 v{target['version']}；旧稿听证证据不会自动完成新句。",
                "若用字订正或拆句构成逐句等价，请编辑提交 equivalence-proof，并由本场次听录员接纳。",
                "合并句必须覆盖每个来源部分；任一来源缺少已证实区间，合并后的新句仍需补讲。",
            ])
        resume = checklist["session_resume_from"]
        if resume:
            instructions.append(
                f"本场次从第 {resume['order']} 项继续：{resume['identity']['content']}"
            )
        else:
            instructions.append("本场次当前修订版的逐句义务均已有证实或已接纳抵充。")
        return {
            "session_id": session_id,
            "session_revision_id": session.get("revision_id"),
            "target_revision_id": target["revision_id"],
            "target_version": target["version"],
            "revision_changed": revision_changed,
            "diff": diff,
            "resume_from": checklist["session_resume_from"],
            "handover_resume_from": checklist["handover_resume_from"],
            "counts": checklist["counts"],
            "items": checklist["items"],
            "instructions": instructions,
        }

    # ------------------------------------------------------------------ narration
    def register_narration(self, session_id: str, data: dict[str, Any]) -> dict[str, Any]:
        session = self.get_session(session_id)
        idem_key = data.get("idempotency_key")
        if idem_key:
            existing = self._fetch_one(
                "SELECT event_id FROM narration_events WHERE session_id=? AND idempotency_key=?",
                (session_id, str(idem_key)),
            )
            if existing:
                event = self.get_narration_event(existing["event_id"])
                event["idempotent_replay"] = True
                return event

        revision_id = data.get("revision_id") or session.get("revision_id")
        revision = self.get_revision(revision_id)
        self._require(revision, "revision_not_found", "登记所引用的讲稿修订版不存在")
        narrator_id = data.get("narrator_id") or session.get("narrator_id")
        if narrator_id:
            self.require_person_role(narrator_id, "narrator")
        start, end = require_interval(data.get("start_at"), data.get("end_at"))
        raw_sentences = data.get("sentences") or data.get("source_sentences") or []
        if not isinstance(raw_sentences, list) or not raw_sentences:
            raise ApiError(400, "missing_sentences", "登记实际讲解必须包含至少一个源句 sentences")

        checklist = None
        if data.get("checklist_id"):
            checklist = self.get_continuation_list(data["checklist_id"])
            if checklist["session_id"] != session_id:
                raise ApiError(403, "checklist_session_mismatch", "接续清单不属于该场次")
            granted_keys = {
                identity_key(i["paragraph_key"], i["occurrence_no"], i["content"])
                for i in checklist["items"] if i.get("authorization") == "granted"
            }
            all_keys = {
                identity_key(i["paragraph_key"], i["occurrence_no"], i["content"])
                for i in checklist["items"]
            }
        else:
            granted_keys = set()
            all_keys = set()

        resolved: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, int, str]] = set()
        for index, raw_ref in enumerate(raw_sentences):
            ref = sentence_ref_from_body(raw_ref) if not isinstance(raw_ref, dict) or (
                not raw_ref.get("sentence_id") and not raw_ref.get("id") and raw_ref.get("content")
            ) else raw_ref
            sentence = self._resolve_sentence(revision["revision_id"], ref)
            key = identity_key(
                sentence["paragraph_key"], sentence["occurrence_no"], sentence["content_norm"]
            )
            if key in seen_keys:
                raise ApiError(400, "duplicate_sentence_in_event", f"同一次讲解登记中源句重复: {sentence['content']}")
            seen_keys.add(key)
            if checklist is not None:
                public_key = identity_key(
                    sentence["paragraph_key"], sentence["occurrence_no"], sentence["content"]
                )
                if public_key not in all_keys:
                    raise ApiError(403, "sentence_not_in_checklist", "申报源句不在所发接续清单中")
                if public_key not in granted_keys:
                    raise ApiError(
                        403,
                        "not_authorized_for_continuation",
                        "该片段在本场次已完成或未获本次接续授权；不能领取重复义务",
                        {"sentence": ref_from_sentence_row(sentence)},
                    )
            resolved.append(sentence)

        if checklist is not None:
            # The issued snapshot can become stale after a late proof or an
            # accepted equivalence.  Re-check the current session obligation so
            # a completed fragment cannot receive another continuation grant.
            fresh_checklist = self.build_checklist(
                session, revision, scope="session", include_reuse=True
            )
            fresh_by_sentence = {
                item.get("sentence_id"): item
                for item in fresh_checklist["items"]
                if item.get("sentence_id")
            }
            for sentence in resolved:
                fresh_item = fresh_by_sentence.get(sentence["sentence_id"])
                if fresh_item and fresh_item.get("session_state") == "covered":
                    raise ApiError(
                        409,
                        "obligation_already_completed_in_session",
                        "该逐句义务已在本场次完成；不能再次领取同一授权",
                        {"sentence": ref_from_sentence_row(sentence),
                         "coverage": fresh_item.get("session_coverage")},
                    )

        event_id = new_id("event")
        now = now_iso()
        try:
            self._execute(
                """
                INSERT INTO narration_events(
                    event_id,session_id,revision_id,narrator_id,start_at,end_at,note,status,
                    idempotency_key,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    event_id, session_id, revision["revision_id"], narrator_id,
                    iso_time(start), iso_time(end), data.get("note"), "registered",
                    str(idem_key) if idem_key else None, now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "duplicate_idempotency_key", "相同幂等键的讲解登记已存在") from exc

        for sentence in resolved:
            claim_id = new_id("claim")
            self._execute(
                """
                INSERT INTO narration_claims(
                    claim_id,event_id,session_id,revision_id,sentence_id,paragraph_key,
                    occurrence_no,content,content_norm,status,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    claim_id, event_id, session_id, revision["revision_id"], sentence["sentence_id"],
                    sentence["paragraph_key"], sentence["occurrence_no"], sentence["content"],
                    sentence["content_norm"], "pending", now,
                ),
            )
        return self.get_narration_event(event_id)

    def get_narration_event(self, event_id: str) -> dict[str, Any]:
        event = self._fetch_one("SELECT * FROM narration_events WHERE event_id=?", (event_id,))
        self._require(event, "narration_event_not_found", f"讲解登记不存在: {event_id}")
        event["claims"] = self._fetch_all(
            "SELECT * FROM narration_claims WHERE event_id=? ORDER BY rowid", (event_id,)
        )
        event["reviews"] = self._fetch_all(
            "SELECT * FROM proof_reviews WHERE event_id=? ORDER BY created_at", (event_id,)
        )
        event["verification_intervals"] = self._fetch_all(
            "SELECT * FROM verification_intervals WHERE source_event_id=? ORDER BY created_at",
            (event_id,),
        )
        active = [v for v in event["verification_intervals"] if v["status"] == "confirmed"]
        event["audience_visible"] = bool(active)
        if active and event["status"] == "registered":
            event["status"] = "confirmed"
        return event

    def list_narration_events(
        self,
        session_id: str | None = None,
        status: str | None = None,
        narrator_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM narration_events WHERE 1=1"
        params: list[Any] = []
        if session_id:
            sql += " AND session_id=?"
            params.append(session_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        if narrator_id:
            sql += " AND narrator_id=?"
            params.append(narrator_id)
        sql += " ORDER BY created_at DESC"
        events = self._fetch_all(sql, tuple(params))
        for event in events:
            event["claims"] = self._fetch_all(
                "SELECT claim_id,sentence_id,paragraph_key,occurrence_no,content,status FROM narration_claims WHERE event_id=? ORDER BY rowid",
                (event["event_id"],),
            )
            event["verification_count"] = self._fetch_one(
                "SELECT COUNT(*) AS c FROM verification_intervals WHERE source_event_id=? AND status='confirmed'",
                (event["event_id"],),
            )["c"]
        return events

    # ------------------------------------------------------------------ verification / proofreading
    def create_verification(self, data: dict[str, Any]) -> dict[str, Any]:
        session_id = data.get("session_id")
        session = self.get_session(session_id)
        transcriber_id = data.get("transcriber_id") or data.get("reviewer_id")
        self.require_person_role(transcriber_id, "transcriber")
        start, end = require_interval(data.get("start_at"), data.get("end_at"))

        idem_key = data.get("idempotency_key")
        if idem_key:
            existing = self._fetch_one(
                "SELECT interval_id FROM verification_intervals WHERE session_id=? AND idempotency_key=?",
                (session_id, str(idem_key)),
            )
            if existing:
                result = self.get_verification(existing["interval_id"])
                result["idempotent_replay"] = True
                return result

        assignment = self._assert_sync_assignment(session_id, transcriber_id, start, end)
        self._assert_transcriber_assignment_conflict(
            transcriber_id, start, end, exclude_assignment_id=assignment["assignment_id"]
        )
        self._assert_transcriber_verification_conflict(transcriber_id, start, end)

        raw_sentences = data.get("sentences") or data.get("verified_sentences") or []
        if not isinstance(raw_sentences, list) or not raw_sentences:
            raise ApiError(400, "missing_verified_sentences", "证实区间必须包含至少一个已核对源句")
        revision_id = data.get("revision_id") or session.get("revision_id")
        resolved = []
        for ref in raw_sentences:
            if not isinstance(ref, dict):
                raise ApiError(400, "invalid_verified_sentence", "已核对源句必须是对象")
            item_revision = ref.get("revision_id") or revision_id
            sentence = self._resolve_sentence(item_revision, ref)
            coverage = ref.get("coverage") or "full"
            if coverage not in ("full", "partial"):
                raise ApiError(400, "invalid_coverage", "coverage 只能是 full 或 partial")
            resolved.append((sentence, coverage, ref.get("fragment")))

        interval_id = new_id("vint")
        now = now_iso()
        source_event_id = data.get("source_event_id")
        with self.db.lock:
            if source_event_id:
                # A corrected re-proof supersedes the prior active interval for
                # the same registered event; audit rows remain.
                self.db.conn.execute(
                    "UPDATE verification_intervals SET status='superseded' WHERE source_event_id=? AND status='confirmed'",
                    (source_event_id,),
                )
            try:
                self.db.conn.execute(
                    """
                    INSERT INTO verification_intervals(
                        interval_id,session_id,transcriber_id,assignment_id,source_event_id,
                        start_at,end_at,status,note,idempotency_key,created_at,confirmed_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        interval_id, session_id, transcriber_id, assignment["assignment_id"],
                        source_event_id, iso_time(start), iso_time(end), "confirmed",
                        data.get("note"), str(idem_key) if idem_key else None, now, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(409, "duplicate_idempotency_key", "相同幂等键的证实记录已存在") from exc
            for sentence, coverage, fragment in resolved:
                self.db.conn.execute(
                    """
                    INSERT INTO verified_links(
                        link_id,interval_id,session_id,revision_id,sentence_id,paragraph_key,
                        occurrence_no,content,content_norm,coverage,fragment,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        new_id("link"), interval_id, session_id, sentence["revision_id"],
                        sentence["sentence_id"], sentence["paragraph_key"], sentence["occurrence_no"],
                        sentence["content"], sentence["content_norm"], coverage, fragment, now,
                    ),
                )
            self.db.conn.commit()
        return self.get_verification(interval_id)

    def _assert_sync_assignment(
        self, session_id: str, transcriber_id: str, start: datetime, end: datetime
    ) -> dict[str, Any]:
        rows = self._fetch_all(
            """
            SELECT * FROM staff_assignments
            WHERE session_id=? AND person_id=? AND role='transcriber' AND status!='cancelled'
            ORDER BY start_at
            """,
            (session_id, transcriber_id),
        )
        matches = []
        for row in rows:
            a_start = parse_time(row["start_at"], "assignment.start_at")
            a_end = parse_time(row["end_at"], "assignment.end_at", required=False)
            if a_start <= start and (a_end is None or a_end >= end):
                matches.append(row)
        if not matches:
            raise ApiError(
                409,
                "no_synchronous_transcriber",
                "该时间窗没有同场派班且覆盖区间的听录员；不能据此显示已讲",
                {
                    "session_id": session_id,
                    "transcriber_id": transcriber_id,
                    "interval": {"start_at": iso_time(start), "end_at": iso_time(end)},
                },
            )
        if len(matches) > 1:
            raise ApiError(
                409,
                "ambiguous_transcriber_assignment",
                "同一时间窗存在多条重叠的同场听录派班，请先手动换人/清理派班",
                {"assignments": [{"assignment_id": r["assignment_id"], "status": r["status"]} for r in matches]},
            )
        return matches[0]

    def get_verification(self, interval_id: str) -> dict[str, Any]:
        row = self._fetch_one(
            """
            SELECT v.*, p.name AS transcriber_name
            FROM verification_intervals v LEFT JOIN people p ON p.person_id=v.transcriber_id
            WHERE v.interval_id=?
            """,
            (interval_id,),
        )
        self._require(row, "verification_not_found", f"证实区间不存在: {interval_id}")
        row["links"] = self._fetch_all(
            "SELECT * FROM verified_links WHERE interval_id=? ORDER BY rowid", (interval_id,)
        )
        return row

    def list_verifications(
        self,
        session_id: str | None = None,
        transcriber_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM verification_intervals WHERE 1=1"
        params: list[Any] = []
        if session_id:
            sql += " AND session_id=?"
            params.append(session_id)
        if transcriber_id:
            sql += " AND transcriber_id=?"
            params.append(transcriber_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY start_at"
        rows = self._fetch_all(sql, tuple(params))
        for row in rows:
            row["links"] = self._fetch_all(
                "SELECT paragraph_key,occurrence_no,content,coverage FROM verified_links WHERE interval_id=?",
                (row["interval_id"],),
            )
        return rows

    def revoke_verification(self, interval_id: str, data: dict[str, Any]) -> dict[str, Any]:
        verification = self.get_verification(interval_id)
        reviewer_id = data.get("reviewer_id")
        if reviewer_id:
            self.require_person_role(reviewer_id, "transcriber")
        note = data.get("reason") or data.get("note") or "撤销错误证实"
        self._execute(
            "UPDATE verification_intervals SET status='revoked', note=? WHERE interval_id=?",
            (f"{verification.get('note') or ''} | revoked: {note}", interval_id),
        )
        return self.get_verification(interval_id)

    def review_event(self, event_id: str, data: dict[str, Any]) -> dict[str, Any]:
        event = self.get_narration_event(event_id)
        reviewer_id = data.get("reviewer_id") or data.get("transcriber_id")
        reviewer = self.require_person_role(reviewer_id, "transcriber")
        decision = data.get("decision") or data.get("action") or "confirm"
        aliases = {"approve": "confirm", "accepted": "confirm", "confirmed": "confirm", "reject": "reject", "correction": "correct", "correct": "correct"}
        decision = aliases.get(str(decision).lower(), decision)
        if decision not in ("confirm", "reject", "correct"):
            raise ApiError(400, "invalid_review_decision", "decision 必须是 confirm/reject/correct")

        idem_key = data.get("idempotency_key")
        if idem_key:
            existing_review = self._fetch_one(
                "SELECT review_id FROM proof_reviews WHERE reviewer_id=? AND idempotency_key=?",
                (reviewer_id, str(idem_key)),
            )
            if existing_review:
                result = self.get_narration_event(event_id)
                result["idempotent_replay"] = True
                return result

        review_id = new_id("review")
        changes = data.get("changes") or data.get("sentences") or []
        if decision == "reject":
            with self.db.lock:
                self.db.conn.execute(
                    "UPDATE narration_events SET status='rejected' WHERE event_id=?", (event_id,)
                )
                self.db.conn.execute(
                    "UPDATE narration_claims SET status='rejected' WHERE event_id=?", (event_id,)
                )
                # A later proofreading rejection withdraws any earlier active
                # confirmation for this same registered interval.
                self.db.conn.execute(
                    """
                    UPDATE verification_intervals
                    SET status='revoked',
                        note=COALESCE(note, '') || ' | proof review rejected'
                    WHERE source_event_id=? AND status='confirmed'
                    """,
                    (event_id,),
                )
                self.db.conn.execute(
                    """
                    INSERT INTO proof_reviews(review_id,event_id,interval_id,session_id,reviewer_id,
                        decision,note,changes_json,idempotency_key,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        review_id, event_id, None, event["session_id"], reviewer_id, "reject",
                        data.get("note"), dumps(changes), str(idem_key) if idem_key else None, now_iso(),
                    ),
                )
                self.db.conn.commit()
            return self.get_narration_event(event_id)

        start = data.get("start_at") or event["start_at"]
        end = data.get("end_at") or event["end_at"]
        claim_by_id = {c["claim_id"]: c for c in event["claims"]}
        link_specs: list[dict[str, Any]] = []
        linked_claim_ids: set[str] = set()
        removed_claim_ids: set[str] = set()

        if not changes:
            for claim in event["claims"]:
                link_specs.append({
                    "revision_id": claim["revision_id"],
                    "sentence_id": claim["sentence_id"],
                    "paragraph_key": claim["paragraph_key"],
                    "occurrence_no": claim["occurrence_no"],
                    "content": claim["content"],
                    "coverage": "full",
                    "claim_id": claim["claim_id"],
                })
                linked_claim_ids.add(claim["claim_id"])
        else:
            for change in changes:
                if not isinstance(change, dict):
                    raise ApiError(400, "invalid_review_change", "校对修改项必须是对象")
                claim_id = change.get("claim_id")
                action = change.get("action") or ("remove" if change.get("remove") else "confirm")
                if action == "remove":
                    if claim_id:
                        removed_claim_ids.add(claim_id)
                    continue
                spec = dict(change.get("sentence_ref") or change)
                if claim_id and claim_id in claim_by_id and not spec.get("sentence_id"):
                    claim = claim_by_id[claim_id]
                    spec.setdefault("revision_id", claim["revision_id"])
                    spec.setdefault("sentence_id", claim["sentence_id"])
                    spec.setdefault("paragraph_key", claim["paragraph_key"])
                    spec.setdefault("occurrence_no", claim["occurrence_no"])
                    spec.setdefault("content", claim["content"])
                spec["coverage"] = change.get("coverage") or spec.get("coverage") or "full"
                if change.get("fragment"):
                    spec["fragment"] = change["fragment"]
                if claim_id:
                    linked_claim_ids.add(claim_id)
                link_specs.append(spec)

        if not link_specs:
            raise ApiError(400, "no_confirmed_mapping", "确认/校对后没有可证实的源句映射；如需全部驳回请使用 reject")

        verification = self.create_verification({
            "session_id": event["session_id"],
            "transcriber_id": reviewer_id,
            "start_at": start,
            "end_at": end,
            "source_event_id": event_id,
            "sentences": link_specs,
            "note": data.get("note"),
            "idempotency_key": f"review-{review_id}" if not idem_key else f"review-{idem_key}",
        })
        interval_id = verification["interval_id"]
        with self.db.lock:
            for claim_id in linked_claim_ids:
                self.db.conn.execute(
                    "UPDATE narration_claims SET status='verified' WHERE claim_id=?", (claim_id,)
                )
            for claim_id in removed_claim_ids:
                self.db.conn.execute(
                    "UPDATE narration_claims SET status='rejected' WHERE claim_id=?", (claim_id,)
                )
            claim_count = len(event["claims"])
            if removed_claim_ids or len(linked_claim_ids) < claim_count:
                event_status = "partially_confirmed"
            else:
                event_status = "confirmed"
            self.db.conn.execute(
                "UPDATE narration_events SET status=? WHERE event_id=?", (event_status, event_id)
            )
            self.db.conn.execute(
                """
                INSERT INTO proof_reviews(review_id,event_id,interval_id,session_id,reviewer_id,
                    decision,note,changes_json,idempotency_key,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    review_id, event_id, interval_id, event["session_id"], reviewer_id, decision,
                    data.get("note"), dumps(changes), str(idem_key) if idem_key else None, now_iso(),
                ),
            )
            self.db.conn.commit()
        result = self.get_narration_event(event_id)
        result["proof_review_id"] = review_id
        result["verification_interval_id"] = interval_id
        return result

    # ------------------------------------------------------------------ equivalence
    def create_equivalence_proof(self, data: dict[str, Any]) -> dict[str, Any]:
        script_id = data.get("script_id")
        script = self._fetch_one("SELECT * FROM scripts WHERE script_id=?", (script_id,))
        self._require(script, "script_not_found", f"讲稿不存在: {script_id}")
        from_revision_id = data.get("from_revision_id")
        to_revision_id = data.get("to_revision_id")
        from_rev = self.get_revision(from_revision_id)
        to_rev = self.get_revision(to_revision_id)
        if not from_rev or from_rev["script_id"] != script_id:
            raise ApiError(404, "from_revision_not_found", "旧稿修订版不属于该讲稿")
        if not to_rev or to_rev["script_id"] != script_id:
            raise ApiError(404, "to_revision_not_found", "新稿修订版不属于该讲稿")
        session_id = data.get("session_id")
        session = self.get_session(session_id)
        if session["script_id"] != script_id:
            raise ApiError(400, "proof_session_script_mismatch", "等价证明对应场次不属于该讲稿")
        editor_id = data.get("editor_id")
        if editor_id:
            self.require_person_role(editor_id, "editor")
        mappings = data.get("mappings") or data.get("proof_mappings") or []
        if not isinstance(mappings, list) or not mappings:
            raise ApiError(400, "missing_mappings", "等价证明必须包含至少一条逐句映射 mappings")

        idem_key = data.get("idempotency_key")
        if idem_key:
            existing = self._fetch_one(
                "SELECT proof_id FROM equivalence_proofs WHERE script_id=? AND idempotency_key=?",
                (script_id, str(idem_key)),
            )
            if existing:
                return self.get_equivalence_proof(existing["proof_id"])

        proof_id = new_id("proof")
        now = now_iso()
        self._execute(
            """
            INSERT INTO equivalence_proofs(
                proof_id,script_id,from_revision_id,to_revision_id,session_id,editor_id,
                status,note,idempotency_key,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                proof_id, script_id, from_revision_id, to_revision_id, session_id, editor_id,
                "submitted", data.get("note"), str(idem_key) if idem_key else None, now,
            ),
        )
        for position, mapping in enumerate(mappings):
            if not isinstance(mapping, dict):
                raise ApiError(400, "invalid_mapping", "等价映射必须是对象")
            source_ref_data = mapping.get("source") if isinstance(mapping.get("source"), dict) else mapping
            target_ref_data = mapping.get("target") if isinstance(mapping.get("target"), dict) else mapping
            source = self._resolve_sentence(from_revision_id, source_ref_data)
            target = self._resolve_sentence(to_revision_id, target_ref_data)
            self._execute(
                """
                INSERT INTO equivalence_mappings(
                    mapping_id,proof_id,source_revision_id,source_sentence_id,
                    source_paragraph_key,source_occurrence_no,source_content,source_content_norm,
                    target_revision_id,target_sentence_id,target_paragraph_key,target_occurrence_no,
                    target_content,target_content_norm,relation,coverage,source_fragment,target_fragment,position
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    new_id("map"), proof_id, from_revision_id, source["sentence_id"],
                    source["paragraph_key"], source["occurrence_no"], source["content"], source["content_norm"],
                    to_revision_id, target["sentence_id"], target["paragraph_key"], target["occurrence_no"],
                    target["content"], target["content_norm"],
                    mapping.get("relation") or self._infer_relation(source["content"], target["content"]),
                    mapping.get("coverage") or "full",
                    mapping.get("source_fragment"), mapping.get("target_fragment"), position,
                ),
            )
        return self.get_equivalence_proof(proof_id)

    @staticmethod
    def _infer_relation(old_content: str, new_content: str) -> str:
        if normalize_text(old_content) == normalize_text(new_content):
            return "same"
        if len(normalize_text(new_content)) > len(normalize_text(old_content)) * 1.4:
            return "split"
        if len(normalize_text(new_content)) < len(normalize_text(old_content)) * 0.7:
            return "merge"
        return "corrected"

    def get_equivalence_proof(self, proof_id: str) -> dict[str, Any]:
        proof = self._fetch_one("SELECT * FROM equivalence_proofs WHERE proof_id=?", (proof_id,))
        self._require(proof, "equivalence_proof_not_found", f"等价证明不存在: {proof_id}")
        proof["mappings"] = self._fetch_all(
            "SELECT * FROM equivalence_mappings WHERE proof_id=? ORDER BY position,rowid", (proof_id,)
        )
        proof["editor"] = self._safe_person(proof.get("editor_id"))
        return proof

    def list_equivalence_proofs(
        self,
        script_id: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM equivalence_proofs WHERE 1=1"
        params: list[Any] = []
        if script_id:
            sql += " AND script_id=?"
            params.append(script_id)
        if session_id:
            sql += " AND session_id=?"
            params.append(session_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC"
        proofs = self._fetch_all(sql, tuple(params))
        for proof in proofs:
            proof["mapping_count"] = self._fetch_one(
                "SELECT COUNT(*) AS c FROM equivalence_mappings WHERE proof_id=?", (proof["proof_id"],)
            )["c"]
        return proofs

    def decide_equivalence_proof(self, proof_id: str, data: dict[str, Any], accept: bool) -> dict[str, Any]:
        proof = self.get_equivalence_proof(proof_id)
        if proof["status"] in ("accepted", "rejected"):
            result = proof
            result["idempotent_replay"] = True
            return result
        reviewer_id = data.get("reviewer_id") or data.get("transcriber_id") or data.get("decided_by")
        reviewer = self.require_person_role(reviewer_id, "transcriber")
        assignment = self._fetch_one(
            """
            SELECT assignment_id FROM staff_assignments
            WHERE session_id=? AND person_id=? AND role='transcriber' AND status!='cancelled'
            LIMIT 1
            """,
            (proof["session_id"], reviewer_id),
        )
        if not assignment:
            raise ApiError(
                403,
                "not_corresponding_session_transcriber",
                "只有相应场次派班的听录员可以接纳/驳回逐句等价证明",
                {"proof_session_id": proof["session_id"], "reviewer_id": reviewer_id},
            )
        status = "accepted" if accept else "rejected"
        self._execute(
            "UPDATE equivalence_proofs SET status=?, decided_at=?, decided_by=?, decision_note=? WHERE proof_id=?",
            (status, now_iso(), reviewer_id, data.get("note"), proof_id),
        )
        return self.get_equivalence_proof(proof_id)

    # ------------------------------------------------------------------ gaps / audience
    def view_gaps(self, params: dict[str, Any]) -> dict[str, Any]:
        script_id = params.get("script_id")
        script = self._fetch_one("SELECT * FROM scripts WHERE script_id=?", (script_id,))
        self._require(script, "script_not_found", f"讲稿不存在: {script_id}")
        revision_id = params.get("revision_id") or script["current_revision_id"]
        revision = self.get_revision(revision_id)
        self._require(revision, "revision_not_found", "查看缺口使用的修订版不存在")
        paragraph_key = params.get("paragraph_key") or params.get("segment_key")
        session_id = params.get("session_id")
        handover_id = params.get("handover_id")
        scope = params.get("scope") or ("session" if session_id else "handover" if handover_id else "script")
        include_summary = _as_bool(params.get("include_summary", "false"))

        session = None
        if session_id:
            session = self.get_session(session_id)
        elif handover_id:
            handover = self.get_handover(handover_id)
            session = {"session_id": None, "handover_id": handover_id, "script_id": script_id,
                       "paragraph_key": paragraph_key}
        else:
            session = {"session_id": None, "handover_id": None, "script_id": script_id,
                       "paragraph_key": paragraph_key}

        checklist = self.build_checklist(session, revision, scope=scope, include_reuse=True)
        items = checklist["items"]
        if paragraph_key:
            items = [i for i in items if i["paragraph_key"] == paragraph_key]
        if not include_summary:
            items = [i for i in items if i["required"]]

        paragraphs: list[dict[str, Any]] = []
        flat_gaps: list[dict[str, Any]] = []
        for paragraph in revision["paragraphs"]:
            if paragraph_key and paragraph["paragraph_key"] != paragraph_key:
                continue
            p_items = [i for i in items if i["paragraph_key"] == paragraph["paragraph_key"]]
            if not p_items:
                continue
            required = [i for i in p_items if i["required"]]
            p_gaps = [i for i in required if i["state"] != "covered"]
            paragraph_view = {
                "paragraph_key": paragraph["paragraph_key"],
                "title": paragraph.get("title"),
                "delivery_mode": paragraph.get("delivery_mode"),
                "items": p_items,
                "counts": {
                    "total": len(required),
                    "covered": sum(i["state"] == "covered" for i in required),
                    "partial": sum(i["state"] == "partial" for i in required),
                    "missing": sum(i["state"] == "missing" for i in required),
                },
                "gap_count": len(p_gaps),
            }
            paragraphs.append(paragraph_view)
            flat_gaps.extend(p_gaps)

        return {
            "script_id": script_id,
            "script_title": script["title"],
            "revision_id": revision["revision_id"],
            "revision_version": revision["version"],
            "scope": checklist["scope"],
            "session_id": session_id,
            "handover_id": handover_id,
            "paragraph_key": paragraph_key,
            "generated_at": now_iso(),
            "summary": {
                "required_total": len([i for i in items if i["required"]]),
                "covered": sum(i["state"] == "covered" for i in items if i["required"]),
                "partial": sum(i["state"] == "partial" for i in items if i["required"]),
                "missing": sum(i["state"] == "missing" for i in items if i["required"]),
            },
            "resume_from": next((i for i in flat_gaps), None),
            "paragraphs": paragraphs,
            "gaps": flat_gaps,
        }

    def audience_view(self, session_id: str, revision_id: str | None = None) -> dict[str, Any]:
        session = self.get_session(session_id)
        rid = revision_id or session.get("revision_id") or self._fetch_one(
            "SELECT current_revision_id AS rid FROM scripts WHERE script_id=?", (session["script_id"],)
        )["rid"]
        revision = self.get_revision(rid)
        self._require(revision, "revision_not_found", "听众视图使用的修订版不存在")
        checklist = self.build_checklist(session, revision, scope="session", include_reuse=True)
        paragraphs = []
        spoken_count = 0
        required_count = 0
        for paragraph in revision["paragraphs"]:
            p_items = [i for i in checklist["items"] if i["paragraph_key"] == paragraph["paragraph_key"] and i["required"]]
            view_items = []
            for item in p_items:
                required_count += 1
                visible = item["session_state"] == "covered"
                spoken_count += int(visible)
                view_items.append({
                    "order": item["order"],
                    "occurrence_no": item["occurrence_no"],
                    "content": item["content"],
                    "spoken": visible,
                    "state": item["session_state"],
                    "evidence": item["session_coverage"]["direct_evidence"] + item["session_coverage"]["equivalence_credit"],
                })
            paragraphs.append({
                "paragraph_key": paragraph["paragraph_key"],
                "title": paragraph.get("title"),
                "sentences": view_items,
            })
        return {
            "session_id": session_id,
            "revision_id": revision["revision_id"],
            "generated_at": now_iso(),
            "policy": "only_confirmed_same_session_intervals_and_accepted_equivalence_credits_are_visible",
            "spoken_count": spoken_count,
            "required_count": required_count,
            "paragraphs": paragraphs,
        }


def canonical_delivery_mode(value: Any) -> str:
    text = str(value or "verbatim").strip().lower()
    if text in ("summary", "summarizable", "摘要", "可摘要"):
        return "summary"
    return "verbatim"


def canonical_requirement(value: Any) -> str:
    text = str(value or "verbatim").strip().lower()
    if text in ("summary", "summarizable", "optional", "摘要"):
        return "summary"
    return "verbatim"


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")
