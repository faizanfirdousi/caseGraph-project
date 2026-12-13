"""Discrepancy detection, LLM adjudication, and human review (§7.8)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import combinations
from typing import Any

from casegraph.ingestion.extract import BudgetExceededError, JobCancelledError, JSONLLMClient
from casegraph.storage.sqlite import EvidenceStore
from casegraph.workspaces.costs import estimate_tokens

COMPARABLE_SLOTS = frozenset({"numeric", "temporal", "attribution"})
VALID_VERDICTS = frozenset({"compatible", "differs", "unclear", "corrected_by_later_statement"})
VALID_REVIEW_STATUSES = frozenset({"unreviewed", "confirmed", "dismissed", "needs_evidence"})

ADJUDICATE_SYSTEM_PROMPT = """You compare two source-attributed claims about the same subject and predicate.
Return a single JSON object with keys "verdict" and "explanation":
- "verdict": one of "compatible", "differs", "unclear", "corrected_by_later_statement"
- "explanation": one neutral sentence explaining the relationship.

Rules:
- Different speakers/attributions (e.g. police vs eyewitness) describing different aspects are "compatible" unless they directly contradict each other on the same claim.
- If one explicitly corrects an earlier statement, return "corrected_by_later_statement" (do NOT declare the later statement to be absolute truth; report what the correction says).
- Conflicting numbers or timestamps from independent sources return "differs"."""


@dataclass(frozen=True)
class ClaimWithCluster:
    claim_key: str
    version_id: str
    document_id: str
    publisher: str | None
    published_at: str | None
    cluster_id: str
    subject_id: str
    predicate: str
    slot_type: str
    value_raw: str
    value_norm: str
    attributed_to: str | None
    quote: str
    time_precision: str


@dataclass(frozen=True)
class DiscrepancyRecord:
    discrepancy_id: str
    claim_key_a: str
    claim_key_b: str
    subject_id: str
    predicate: str
    verdict: str
    explanation: str
    review_status: str
    note: str | None
    created_at: str
    claim_a: dict[str, Any] | None = None
    claim_b: dict[str, Any] | None = None


def _temporal_comparable(prec_a: str, prec_b: str) -> bool:
    """Never compare a date-only claim with an exact clock-time claim (§7.8)."""
    if "unknown" in (prec_a, prec_b):
        return False
    clock_prec = {"exact"}
    date_prec = {"day", "month", "year", "inferred_from_pub"}
    return not (
        (prec_a in clock_prec and prec_b in date_prec)
        or (prec_b in clock_prec and prec_a in date_prec)
    )


def find_candidate_pairs(store: EvidenceStore, *, known_at: str | None = None) -> list[tuple[ClaimWithCluster, ClaimWithCluster]]:
    """Apply §7.8 trigger rule: active claims, different clusters, same (subject_id, predicate), different value_norm."""
    sql = """
        SELECT c.*, dv.document_id, dv.published_at, d.publisher,
               COALESCE(dc.cluster_id, 'solo:' || dv.document_id) AS cluster_id
        FROM claims c
        JOIN document_versions dv ON dv.version_id = c.version_id
        JOIN documents d ON d.document_id = dv.document_id
        JOIN ingestion_runs ir ON ir.run_id = c.run_id
        LEFT JOIN dedup_clusters dc ON dc.version_id = c.version_id
        WHERE c.state = 'active'
          AND ir.status = 'committed'
          AND d.corpus = 'incident'
    """
    params: tuple[Any, ...] = ()
    if known_at is not None:
        sql += " AND ir.known_at <= ?"
        params = (known_at,)
    sql += " ORDER BY dv.published_at ASC, c.claim_key ASC"

    rows = store.execute(sql, params).fetchall()
    by_slot: dict[tuple[str, str, str], list[ClaimWithCluster]] = {}
    for r in rows:
        slot = r["slot_type"] or ""
        if slot not in COMPARABLE_SLOTS or not r["subject_id"]:
            continue
        item = ClaimWithCluster(
            claim_key=r["claim_key"],
            version_id=r["version_id"],
            document_id=r["document_id"],
            publisher=r["publisher"],
            published_at=r["published_at"],
            cluster_id=r["cluster_id"],
            subject_id=r["subject_id"],
            predicate=r["predicate"],
            slot_type=slot,
            value_raw=r["value_raw"] or "",
            value_norm=r["value_norm"] or "",
            attributed_to=r["attributed_to"],
            quote=r["quote"] or "",
            time_precision=r["time_precision"] or "unknown",
        )
        by_slot.setdefault((item.subject_id, item.predicate, item.slot_type), []).append(item)

    pairs: list[tuple[ClaimWithCluster, ClaimWithCluster]] = []
    for group in by_slot.values():
        for a, b in combinations(group, 2):
            if a.cluster_id == b.cluster_id:
                continue
            if a.value_norm == b.value_norm:
                continue
            if a.slot_type == "temporal" and not _temporal_comparable(a.time_precision, b.time_precision):
                continue
            pairs.append((a, b))
    return pairs


def _discrepancy_id(key_a: str, key_b: str) -> str:
    lo, hi = sorted((key_a, key_b))
    return hashlib.sha256(f"{lo}|{hi}".encode()).hexdigest()[:24]


def _format_adjudicate_prompt(a: ClaimWithCluster, b: ClaimWithCluster) -> str:
    return (
        f"Subject: {a.subject_id} | Predicate: {a.predicate} | Slot: {a.slot_type}\n\n"
        f"Claim A:\n"
        f"  publisher: {a.publisher}\n"
        f"  published_at: {a.published_at}\n"
        f"  attributed_to: {a.attributed_to or a.publisher}\n"
        f"  value_raw: {a.value_raw} (norm={a.value_norm})\n"
        f"  quote: {a.quote}\n\n"
        f"Claim B:\n"
        f"  publisher: {b.publisher}\n"
        f"  published_at: {b.published_at}\n"
        f"  attributed_to: {b.attributed_to or b.publisher}\n"
        f"  value_raw: {b.value_raw} (norm={b.value_norm})\n"
        f"  quote: {b.quote}\n"
    )


def _adjudicate_pair_with_usage(
    llm: JSONLLMClient,
    a: ClaimWithCluster,
    b: ClaimWithCluster,
) -> tuple[str, str, int, int]:
    """Ask the LLM judge only on the two quotes + metadata, returning token usage too."""
    user_prompt = _format_adjudicate_prompt(a, b)
    if hasattr(llm, "complete_json_with_usage"):
        resp, in_tok, out_tok = llm.complete_json_with_usage(  # type: ignore[attr-defined]
            system=ADJUDICATE_SYSTEM_PROMPT, user=user_prompt
        )
    else:
        resp = llm.complete_json(system=ADJUDICATE_SYSTEM_PROMPT, user=user_prompt)
        in_tok = estimate_tokens(ADJUDICATE_SYSTEM_PROMPT + "\n" + user_prompt)
        out_tok = estimate_tokens(json.dumps(resp))
    verdict = str(resp.get("verdict") or "unclear").strip()
    if verdict not in VALID_VERDICTS:
        verdict = "unclear"
    explanation = str(resp.get("explanation") or "").strip() or "No explanation provided."
    return verdict, explanation, in_tok, out_tok


def adjudicate_pair(
    llm: JSONLLMClient,
    a: ClaimWithCluster,
    b: ClaimWithCluster,
) -> tuple[str, str]:
    """Ask the LLM judge only on the two quotes + metadata."""
    verdict, explanation, _in_tok, _out_tok = _adjudicate_pair_with_usage(llm, a, b)
    return verdict, explanation


def detect_and_store_discrepancies(
    store: EvidenceStore,
    *,
    llm: JSONLLMClient,
    known_at: str | None = None,
    max_llm_calls: int | None = None,
    calls_used_out: list[int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    before_llm_call: Callable[[str, str, str, str], Any] | None = None,
    on_llm_usage: Callable[[str, str | None, str, int, int, Any], None] | None = None,
    on_llm_abort: Callable[[Any], None] | None = None,
) -> list[DiscrepancyRecord]:
    """Run trigger rule + LLM adjudication, caching verdicts by claim pair in llm_cache."""
    pairs = find_candidate_pairs(store, known_at=known_at)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    stored: list[DiscrepancyRecord] = []
    calls_used = 0

    for a, b in pairs:
        did = _discrepancy_id(a.claim_key, b.claim_key)
        existing = store.execute(
            "SELECT d.*, r.status AS review_status, r.note AS review_note "
            "FROM discrepancies d LEFT JOIN reviews r ON r.discrepancy_id = d.discrepancy_id "
            "WHERE d.discrepancy_id = ?",
            (did,),
        ).fetchone()
        if existing:
            stored.append(
                DiscrepancyRecord(
                    discrepancy_id=existing["discrepancy_id"],
                    claim_key_a=existing["claim_key_a"],
                    claim_key_b=existing["claim_key_b"],
                    subject_id=existing["subject_id"],
                    predicate=existing["predicate"],
                    verdict=existing["verdict"],
                    explanation=existing["explanation"],
                    review_status=existing["review_status"] or "unreviewed",
                    note=existing["review_note"],
                    created_at=existing["created_at"],
                )
            )
            continue

        lo_ck, hi_ck = sorted((a.claim_key, b.claim_key))
        pair_cache_key = f"adjudicate-v1|{lo_ck}|{hi_ck}|{llm.model}"
        cached = store.execute(
            "SELECT response FROM llm_cache WHERE cache_key = ?", (pair_cache_key,)
        ).fetchone()
        if cached is not None:
            parsed = json.loads(cached["response"])
            verdict = str(parsed.get("verdict") or "unclear")
            explanation = str(parsed.get("explanation") or "")
        else:
            if cancel_check is not None and cancel_check():
                if calls_used_out is not None:
                    calls_used_out.append(calls_used)
                raise JobCancelledError("cancelled")
            if max_llm_calls is not None and calls_used >= max_llm_calls:
                if calls_used_out is not None:
                    calls_used_out.append(calls_used)
                raise BudgetExceededError("budget_exceeded")
            adj_prompt = _format_adjudicate_prompt(a, b)
            res_tok = (
                before_llm_call("adjudication", llm.model, ADJUDICATE_SYSTEM_PROMPT, adj_prompt)
                if before_llm_call is not None
                else None
            )
            calls_used += 1
            try:
                verdict, explanation, in_tok, out_tok = _adjudicate_pair_with_usage(llm, a, b)
            except Exception:
                if on_llm_abort is not None and res_tok is not None:
                    on_llm_abort(res_tok)
                raise
            if on_llm_usage is not None:
                on_llm_usage("adjudication", None, llm.model, in_tok, out_tok, res_tok)
            store.execute(
                "INSERT OR REPLACE INTO llm_cache(cache_key, response, model, created_at) VALUES (?,?,?,?)",
                (pair_cache_key, json.dumps({"verdict": verdict, "explanation": explanation}), llm.model, now),
            )
            store.commit()

        if verdict == "compatible":
            # Compatible pairs (e.g. complementary police vs witness observations) are not flagged.
            continue

        store.execute(
            "INSERT INTO discrepancies"
            "(discrepancy_id, claim_key_a, claim_key_b, subject_id, predicate, verdict, explanation, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (did, a.claim_key, b.claim_key, a.subject_id, a.predicate, verdict, explanation, now),
        )
        store.execute(
            "INSERT INTO reviews(review_id, discrepancy_id, status, note, reviewed_at) "
            "VALUES (?,?,?,?,?)",
            (f"rev:{did}", did, "unreviewed", None, now),
        )
        store.commit()
        stored.append(
            DiscrepancyRecord(
                discrepancy_id=did,
                claim_key_a=a.claim_key,
                claim_key_b=b.claim_key,
                subject_id=a.subject_id,
                predicate=a.predicate,
                verdict=verdict,
                explanation=explanation,
                review_status="unreviewed",
                note=None,
                created_at=now,
            )
        )
    if calls_used_out is not None:
        calls_used_out.append(calls_used)
    return stored


def list_discrepancies(store: EvidenceStore) -> list[DiscrepancyRecord]:
    rows = store.execute(
        """
        SELECT d.*,
               COALESCE(r.status, 'unreviewed') AS review_status,
               r.note AS review_note
        FROM discrepancies d
        LEFT JOIN reviews r ON r.discrepancy_id = d.discrepancy_id
        ORDER BY d.created_at ASC, d.discrepancy_id ASC
        """
    ).fetchall()
    out: list[DiscrepancyRecord] = []
    for row in rows:
        ca = _load_claim_detail(store, row["claim_key_a"])
        cb = _load_claim_detail(store, row["claim_key_b"])
        out.append(
            DiscrepancyRecord(
                discrepancy_id=row["discrepancy_id"],
                claim_key_a=row["claim_key_a"],
                claim_key_b=row["claim_key_b"],
                subject_id=row["subject_id"],
                predicate=row["predicate"],
                verdict=row["verdict"],
                explanation=row["explanation"],
                review_status=row["review_status"],
                note=row["review_note"],
                created_at=row["created_at"],
                claim_a=ca,
                claim_b=cb,
            )
        )
    return out


def _load_claim_detail(store: EvidenceStore, ck: str) -> dict[str, Any] | None:
    r = store.execute(
        """
        SELECT c.claim_key, c.version_id, c.value_raw, c.value_norm, c.attributed_to,
               c.quote, c.char_start, c.char_end, c.event_time, c.time_precision,
               d.document_id, d.publisher, d.title, dv.published_at,
               COALESCE(dc.cluster_id, 'solo:' || d.document_id) AS cluster_id
        FROM claims c
        JOIN document_versions dv ON dv.version_id = c.version_id
        JOIN documents d ON d.document_id = dv.document_id
        LEFT JOIN dedup_clusters dc ON dc.version_id = c.version_id
        WHERE c.claim_key = ?
        """,
        (ck,),
    ).fetchone()
    return dict(r) if r else None


def record_review(
    store: EvidenceStore,
    *,
    discrepancy_id: str,
    status: str,
    note: str | None = None,
) -> dict[str, Any]:
    if status not in VALID_REVIEW_STATUSES:
        raise ValueError(f"invalid review status {status!r}; expected {sorted(VALID_REVIEW_STATUSES)}")
    exists = store.execute(
        "SELECT 1 FROM discrepancies WHERE discrepancy_id = ?", (discrepancy_id,)
    ).fetchone()
    if not exists:
        raise KeyError(f"unknown discrepancy_id: {discrepancy_id}")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    store.execute(
        "INSERT OR REPLACE INTO reviews(review_id, discrepancy_id, status, note, reviewed_at) "
        "VALUES (?,?,?,?,?)",
        (f"rev:{discrepancy_id}", discrepancy_id, status, note, now),
    )
    store.commit()
    return {
        "discrepancy_id": discrepancy_id,
        "status": status,
        "note": note,
        "reviewed_at": now,
    }
