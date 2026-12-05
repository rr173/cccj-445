"""Pure domain helpers: time, identities, revision alignment and coverage."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import quote


class ApiError(Exception):
    def __init__(
        self,
        status: int = 400,
        code: str = "bad_request",
        message: str = "请求无效",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_time(value: Any, field: str = "time", required: bool = True) -> datetime | None:
    if value is None or value == "":
        if required:
            raise ApiError(400, "missing_time", f"缺少时间字段 {field}")
        return None
    if isinstance(value, (int, float)):
        # Unix seconds are accepted for convenience.
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ApiError(
            400,
            "invalid_time",
            f"{field} 不是有效的 ISO-8601 时间: {value!r}",
        ) from exc
    if dt.tzinfo is None:
        # Local deployment input without an offset is interpreted as UTC.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_time(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def require_interval(start: Any, end: Any, start_field: str = "start_at", end_field: str = "end_at") -> tuple[datetime, datetime]:
    s = parse_time(start, start_field)
    e = parse_time(end, end_field)
    assert s is not None and e is not None
    if e <= s:
        raise ApiError(400, "invalid_interval", f"{end_field} 必须晚于 {start_field}")
    return s, e


def intervals_overlap(
    a_start: datetime,
    a_end: datetime | None,
    b_start: datetime,
    b_end: datetime | None,
) -> bool:
    """Half-open interval overlap; an open end means +infinity."""
    a_end = a_end or datetime.max.replace(tzinfo=timezone.utc)
    b_end = b_end or datetime.max.replace(tzinfo=timezone.utc)
    return a_start < b_end and b_start < a_end


def normalize_text(value: Any) -> str:
    """Canonical text key. Display text is never altered."""
    if value is None:
        return ""
    return re.sub(r"\s+", "", str(value)).strip()


def text_key(value: Any) -> str:
    return normalize_text(value)


def identity_key(paragraph_key: Any, occurrence_no: Any, content: Any) -> tuple[str, int, str]:
    try:
        occ = int(occurrence_no)
    except (TypeError, ValueError) as exc:
        raise ApiError((400, "invalid_occurrence", "出现编号必须是整数")) from exc
    return (str(paragraph_key), occ, text_key(content))


def ref_from_sentence_row(row: Any) -> dict[str, Any]:
    return {
        "paragraph_key": row["paragraph_key"],
        "occurrence_no": int(row["occurrence_no"]),
        "content": row["content"],
        "content_key": row["content_norm"],
        "sentence_id": row["sentence_id"],
        "position": int(row["position"]),
    }


def ref_key(ref: dict[str, Any]) -> tuple[str, int, str]:
    return identity_key(
        ref.get("paragraph_key"),
        ref.get("occurrence_no", ref.get("occurrence", 1)),
        ref.get("content", ref.get("text", "")),
    )


def sentence_ref_from_body(body: dict[str, Any], default_paragraph: str | None = None) -> dict[str, Any]:
    """Accept either a sentence_id or the public identity tuple."""
    if "sentence_ref" in body and isinstance(body["sentence_ref"], dict):
        ref = body["sentence_ref"]
    else:
        ref = body
    paragraph_key = ref.get("paragraph_key") or ref.get("paragraph") or default_paragraph
    occurrence = ref.get("occurrence_no", ref.get("occurrence", ref.get("index", 1)))
    content = ref.get("content") or ref.get("text") or ref.get("sentence")
    if not paragraph_key:
        raise ApiError(400, "missing_paragraph_key", "句子引用缺少 paragraph_key")
    if content is None or str(content).strip() == "":
        raise ApiError(400, "missing_content", "句子引用缺少指定内容 content")
    return {
        "paragraph_key": str(paragraph_key),
        "occurrence_no": int(occurrence),
        "content": str(content),
        "content_key": text_key(content),
        "sentence_id": ref.get("sentence_id") or ref.get("id"),
    }


def first_missing_order(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in items:
        if item.get("state") != "covered":
            return item
    return None


def safe_filename_component(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)[:80] or "x"


def query_string(params: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        parts.append(f"{quote(str(key))}={quote(str(value), safe='')}")
    return "&".join(parts)


@dataclass
class CoverageResult:
    state: str
    direct: list[dict[str, Any]]
    equivalence: list[dict[str, Any]]
    missing_sources: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "direct_evidence": self.direct,
            "equivalence_credit": self.equivalence,
            "missing_sources": self.missing_sources,
        }


def _evidence_brief(row: Any) -> dict[str, Any]:
    return {
        "interval_id": row["interval_id"],
        "session_id": row["session_id"],
        "transcriber_id": row["transcriber_id"],
        "start_at": row["start_at"],
        "end_at": row["end_at"],
        "coverage": row["coverage"] if "coverage" in row.keys() else "full",
        "fragment": row["fragment"] if "fragment" in row.keys() else None,
        "link_id": row["link_id"],
    }


def evaluate_sentence_coverage(
    target: dict[str, Any],
    evidence: list[Any],
    mappings: list[Any],
) -> CoverageResult:
    """Evaluate one current obligation.

    ``evidence`` contains confirmed verified links joined to intervals.  Each row
    has identity columns and coverage.  ``mappings`` are accepted equivalence
    mappings whose target is this sentence.  Multiple mappings are all required
    (this is the merge case: every source part must be really heard).
    """
    target_key = identity_key(
        target["paragraph_key"], target["occurrence_no"], target["content"]
    )

    direct = [_evidence_brief(e) for e in evidence if identity_key(
        e["paragraph_key"], e["occurrence_no"], e["content_norm"] if "content_norm" in e.keys() else e["content"]
    ) == target_key]

    direct_full = [e for e in direct if e["coverage"] == "full"]
    if direct_full:
        return CoverageResult("covered", direct, [], [])

    equiv_details: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    satisfied_any = bool(direct)

    for mapping in mappings:
        source_key = identity_key(
            mapping["source_paragraph_key"],
            mapping["source_occurrence_no"],
            mapping["source_content_norm"] if "source_content_norm" in mapping.keys() else mapping["source_content"],
        )
        source_rows = [
            e for e in evidence
            if identity_key(
                e["paragraph_key"],
                e["occurrence_no"],
                e["content_norm"] if "content_norm" in e.keys() else e["content"],
            ) == source_key
        ]
        full_rows = [e for e in source_rows if (e["coverage"] or "full") == "full"]
        mapping_coverage = mapping["coverage"] if "coverage" in mapping.keys() else "full"

        if mapping_coverage == "full" and full_rows:
            chosen = full_rows[0]
            equiv_details.append({
                "mapping_id": mapping["mapping_id"],
                "proof_id": mapping["proof_id"],
                "relation": mapping["relation"],
                "source_ref": {
                    "paragraph_key": mapping["source_paragraph_key"],
                    "occurrence_no": int(mapping["source_occurrence_no"]),
                    "content": mapping["source_content"],
                },
                "evidence": _evidence_brief(chosen),
                "coverage": "full",
            })
            satisfied_any = True
        elif source_rows:
            # A verified fragment can give partial credit only.
            chosen = source_rows[0]
            equiv_details.append({
                "mapping_id": mapping["mapping_id"],
                "proof_id": mapping["proof_id"],
                "relation": mapping["relation"],
                "source_ref": {
                    "paragraph_key": mapping["source_paragraph_key"],
                    "occurrence_no": int(mapping["source_occurrence_no"]),
                    "content": mapping["source_content"],
                },
                "evidence": _evidence_brief(chosen),
                "coverage": chosen["coverage"] or "partial",
                "source_fragment": mapping["source_fragment"] if "source_fragment" in mapping.keys() else None,
                "target_fragment": mapping["target_fragment"] if "target_fragment" in mapping.keys() else None,
            })
            satisfied_any = True
            missing.append({
                "mapping_id": mapping["mapping_id"],
                "proof_id": mapping["proof_id"],
                "source_ref": {
                    "paragraph_key": mapping["source_paragraph_key"],
                    "occurrence_no": int(mapping["source_occurrence_no"]),
                    "content": mapping["source_content"],
                },
                "reason": "source_only_partially_verified",
            })
        else:
            missing.append({
                "mapping_id": mapping["mapping_id"],
                "proof_id": mapping["proof_id"],
                "source_ref": {
                    "paragraph_key": mapping["source_paragraph_key"],
                    "occurrence_no": int(mapping["source_occurrence_no"]),
                    "content": mapping["source_content"],
                },
                "reason": "no_confirmed_speech_interval",
            })

    if mappings and not missing:
        return CoverageResult("covered", direct, equiv_details, [])
    if satisfied_any or missing:
        return CoverageResult("partial", direct, equiv_details, missing)
    return CoverageResult("missing", direct, equiv_details, missing)


def _char_similarity(a: str, b: str) -> float:
    import difflib

    return difflib.SequenceMatcher(None, normalize_text(a), normalize_text(b), autojunk=False).ratio()


def diff_sentence_lists(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> dict[str, Any]:
    """Editorial diff for resume guidance.

    Exact public identity ``(paragraph_key, occurrence_no, content)`` is
    authoritative for coverage.  This heuristic labels likely wording
    corrections, splits and merges so a live session can be told where to
    resume; accepted equivalence proofs remain the credit mechanism.
    """
    from collections import OrderedDict

    old_by_paragraph: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    new_by_paragraph: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    for sentence in old:
        old_by_paragraph.setdefault(sentence["paragraph_key"], []).append(sentence)
    for sentence in new:
        new_by_paragraph.setdefault(sentence["paragraph_key"], []).append(sentence)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    split_candidates: list[dict[str, Any]] = []
    merge_candidates: list[dict[str, Any]] = []

    for paragraph_key in old_by_paragraph.keys() | new_by_paragraph.keys():
        old_block = old_by_paragraph.get(paragraph_key, [])
        new_block = new_by_paragraph.get(paragraph_key, [])
        old_texts = [normalize_text(s["content"]) for s in old_block]
        new_texts = [normalize_text(s["content"]) for s in new_block]

        # Exact sentence-level matches first.
        import difflib

        matcher = difflib.SequenceMatcher(a=old_texts, b=new_texts, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            removed.extend(_public_sentence(s) for s in old_block[i1:i2])
            added.extend(_public_sentence(s) for s in new_block[j1:j2])

        # Heuristic 1 -> many split alignment.
        for oi, old_sentence in enumerate(old_block):
            best: tuple[float, int, int] | None = None
            for j in range(len(new_block)):
                for k in range(j + 2, len(new_block) + 1):
                    combined = "".join(new_texts[j:k])
                    score = _char_similarity(old_sentence["content"], combined)
                    # Require meaningful shared wording, not merely length.
                    if score >= 0.42 and (best is None or score > best[0]):
                        best = (score, j, k)
            if best:
                _, j, k = best
                split_candidates.append({
                    "paragraph_key": paragraph_key,
                    "similarity": round(best[0], 3),
                    "old": _public_sentence(old_sentence),
                    "new": [_public_sentence(s) for s in new_block[j:k]],
                })

        # Heuristic many -> 1 merge alignment.
        for nj, new_sentence in enumerate(new_block):
            best = None
            for i in range(len(old_block)):
                for k in range(i + 2, len(old_block) + 1):
                    combined = "".join(old_texts[i:k])
                    score = _char_similarity(combined, new_sentence["content"])
                    if score >= 0.42 and (best is None or score > best[0]):
                        best = (score, i, k)
            if best:
                _, i, k = best
                merge_candidates.append({
                    "paragraph_key": paragraph_key,
                    "similarity": round(best[0], 3),
                    "old": [_public_sentence(s) for s in old_block[i:k]],
                    "new": _public_sentence(new_sentence),
                })

        # Likely one-to-one wording corrections.
        for old_sentence in old_block:
            scored = [
                (_char_similarity(old_sentence["content"], new_sentence["content"]), new_sentence)
                for new_sentence in new_block
            ]
            scored.sort(key=lambda item: item[0], reverse=True)
            if scored and scored[0][0] >= 0.55:
                score, new_sentence = scored[0]
                if normalize_text(old_sentence["content"]) != normalize_text(new_sentence["content"]):
                    changed.append({
                        "paragraph_key": paragraph_key,
                        "old": _public_sentence(old_sentence),
                        "new": _public_sentence(new_sentence),
                        "similarity": round(score, 3),
                        "likely": "wording_correction",
                    })

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "split_candidates": split_candidates,
        "merge_candidates": merge_candidates,
    }


def _public_sentence(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "sentence_id": row.get("sentence_id"),
        "paragraph_key": row.get("paragraph_key"),
        "position": row.get("position"),
        "occurrence_no": int(row["occurrence_no"]),
        "content": row["content"],
        "requirement": row.get("requirement", "verbatim"),
        "delivery_mode": row.get("delivery_mode"),
    }
