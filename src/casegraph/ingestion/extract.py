"""Structured claim & relation extraction + idempotent incident ingestion (Step B).

Uses a pluggable JSON LLM client so unit tests run offline with a fake client,
while production uses the pinned OpenAI model (`gpt-4o-mini`, temperature 0)
with `published_at` supplied in the prompt for relative-date resolution.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from casegraph.config import BudgetExceededError, UnknownModelPriceError, require_api_key
from casegraph.graph.gateway import GraphGateway
from casegraph.graph.vocabulary import ALL_RELATION_TYPES, ENTITY_TYPES
from casegraph.ingestion.dedup import DedupItem, build_clusters
from casegraph.ingestion.normalize import chunk_text, normalize_body
from casegraph.ingestion.validate import (
    VALID_SLOT_TYPES,
    VALID_TIME_PRECISIONS,
    ValidatedClaim,
    ValidatedEntity,
    ValidatedRelation,
    locate_quote_span,
    validate_extraction,
)
from casegraph.storage.sqlite import (
    EvidenceStore,
    claim_key,
    content_hash,
    document_id_from_url,
    version_id_for,
)

EXTRACT_PROMPT_VERSION = "extract-v3"

EXTRACT_SYSTEM_PROMPT = f"""You extract structured evidence claims and entity relations from a news article.
You MUST return a single JSON object matching this exact schema:
{{
  "entities": [
    {{"type": "Person|Organization|Location|Event|Product", "name": "canonical entity name"}}
  ],
  "relations": [
    {{
      "subject_type": "Person|Organization|Location|Event|Product",
      "subject_name": "canonical entity name",
      "predicate": "CONTROLLED_PREDICATE",
      "object_type": "Person|Organization|Location|Event|Product",
      "object_name": "canonical entity name",
      "event_time": "ISO-8601 string or null",
      "quote": "exact verbatim substring from the article body"
    }}
  ],
  "claims": [
    {{
      "subject_type": "Person|Organization|Location|Event|Product",
      "subject_name": "canonical subject entity name (keep consistent across articles, e.g. North Bridge, Acme Transit)",
      "predicate": "concise_snake_case_attribute (e.g. affected_count, estimated_cost, event_time, reported_cause, safety_status, facility_capacity)",
      "slot_type": "numeric|temporal|attribution|entity",
      "value_raw": "raw value phrase from text",
      "value_norm": "normalized value (e.g. 12:units, usd:4200000, 2026-11-04T06:15:00Z, 55:percent)",
      "attributed_to": "attributed speaker or organization, or null",
      "quote": "exact verbatim substring from the article body",
      "event_time": "ISO-8601 string or null",
      "time_precision": "exact|day|month|year|inferred_from_pub|unknown",
      "confidence": 0.9
    }}
  ]
}}

Controlled entity types: {sorted(ENTITY_TYPES)}
Controlled relation predicates: {sorted(ALL_RELATION_TYPES)}
Allowed slot_type values: {sorted(VALID_SLOT_TYPES)}
Allowed time_precision values: {sorted(VALID_TIME_PRECISIONS)}

Rules:
1. Every "quote" MUST be copied verbatim from the article body (never paraphrase).
2. Always include "subject_name", "predicate", and "quote" on every relation and claim.
3. If an "Incident" context line is given, use that exact Event name (subject_type="Event") for claims about the overall incident (counts, damages, event time, cause, status) so claims across articles resolve to the same subject.
4. Resolve relative dates ("yesterday", "today", "last week") against the provided published_at timestamp and set time_precision accordingly.
5. Extract every numeric figure, timestamp, and attributed statement (especially conflicting or corrected figures) into "claims".
6. Never invent facts not stated in the article body."""

_NUM_RE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*([a-z%]+)?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def _estimate_tokens_fallback(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


class JobCancelledError(RuntimeError):
    """Raised when a job is cancelled mid-execution."""


class JSONLLMClient(Protocol):
    """Minimal JSON-returning LLM client interface (fakeable in tests)."""

    model: str

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        ...


def _is_retryable_llm_error(exc: Exception) -> bool:
    """Return True for HTTP 429 rate-limit or 5xx transient server errors."""
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return any(
        tok in cls_name
        for tok in ("ratelimit", "internalserver", "serviceunavailable", "badgateway")
    ) or any(tok in msg for tok in ("429", "503", "unavailable"))


def _strip_json_fences(raw: str) -> str:
    stripped = raw.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped


class LitellmJSONClient:
    """Production JSON LLM client via litellm (temperature 0; requires API key, no stub fallback)."""

    def __init__(
        self,
        model: str = "gpt-4o-mini",
        *,
        max_tokens: int = 4096,
        max_attempts: int = 4,
        base_delay: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[], float] = random.random,
    ) -> None:
        require_api_key(f"LitellmJSONClient ({model})", model=model)
        self.model = model
        self.max_tokens = max_tokens
        self.max_attempts = max(1, int(max_attempts))
        self.base_delay = float(base_delay)
        self._sleep = sleep_fn
        self._jitter = jitter_fn

    def complete_json_with_usage(self, *, system: str, user: str) -> tuple[dict[str, Any], int, int]:
        import litellm

        require_api_key(f"LitellmJSONClient ({self.model})", model=self.model)
        extra: dict[str, Any] = (
            {"drop_params": True}
            if self.model.startswith(("gemini/", "bedrock/", "bedrock_mantle/"))
            else {}
        )
        call_max_tokens = self.max_tokens
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = litellm.completion(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    temperature=0,
                    max_tokens=call_max_tokens,
                    response_format={"type": "json_object"},
                    **extra,
                )
                choice = resp.choices[0]
                raw = _strip_json_fences(choice.message.content or "")
                parsed = json.loads(raw)
                usage = getattr(resp, "usage", None)
                in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
                if in_tok <= 0:
                    in_tok = _estimate_tokens_fallback(system + "\n" + user)
                if out_tok <= 0:
                    out_tok = _estimate_tokens_fallback(raw)
                return parsed, in_tok, out_tok
            except Exception as exc:
                last_exc = exc
                is_json_retry = isinstance(exc, json.JSONDecodeError)
                if attempt >= self.max_attempts or not (_is_retryable_llm_error(exc) or is_json_retry):
                    raise
                if is_json_retry:
                    call_max_tokens = min(16384, max(call_max_tokens * 2, 8192))
                delay = self.base_delay * (2 ** (attempt - 1)) * (0.5 + 0.5 * self._jitter())
                self._sleep(delay)
        assert last_exc is not None
        raise last_exc

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        parsed, _in_tok, _out_tok = self.complete_json_with_usage(system=system, user=user)
        return parsed


def normalize_slot_value(slot_type: str, value_raw: str) -> str:
    """Deterministic normalization for numeric, temporal, attribution, and entity values."""
    text = _WS_RE.sub(" ", (value_raw or "").strip())
    if not text:
        return ""
    if slot_type == "numeric":
        lowered = text.lower().replace(",", "")
        m = _NUM_RE.search(lowered)
        if m:
            num = float(m.group(1))
            unit = (m.group(2) or "").lower()
            mult = {"thousand": 1e3, "million": 1e6, "billion": 1e9}.get(unit, 1.0)
            scaled = num * mult
            if "$" in text or "usd" in lowered:
                return f"usd:{scaled:g}"
            if unit and unit not in {"thousand", "million", "billion"}:
                # Preserve generic trailing unit (skip filler words like "shipping" if followed by nothing else)
                if unit in {"percent", "%"}:
                    return f"{scaled:g}:percent"
                return f"{scaled:g}:{unit}"
            return f"{scaled:g}"
    if slot_type == "temporal":
        return text
    return text.lower()


def resolve_canonical_url(article: dict[str, Any]) -> str:
    """Return canonical_url or a deterministic synthetic URN for pasted/uploaded articles."""
    raw = str(article.get("canonical_url") or "").strip()
    if raw:
        return raw
    norm_body = normalize_body(str(article.get("body") or ""))
    material = "|".join(
        [
            str(article.get("title") or "").strip(),
            str(article.get("publisher") or "").strip(),
            str(article.get("published_at") or "").strip(),
            content_hash(norm_body),
        ]
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"urn:casegraph:article:{digest}"


def _norm_subject(name: str) -> str:
    return _WS_RE.sub(" ", name.strip().lower())


@dataclass
class ExtractedDocumentBundle:
    version_id: str
    entities: list[ValidatedEntity]
    relations: list[ValidatedRelation]
    claims: list[ValidatedClaim]

    def to_insert_facts_payload(self) -> dict[str, Any]:
        return {
            "entities": [
                {"id": e.entity_id, "type": e.entity_type, "name": e.name}
                for e in self.entities
            ],
            "relations": [
                {
                    "from_entity": r.subject_id,
                    "type": r.predicate,
                    "to_entity": r.object_id,
                    "event_time": r.event_time,
                    "evidence": [{"quote": r.quote, "source_id": r.source_id}],
                }
                for r in self.relations
            ],
        }


def build_extraction_prompt(
    *,
    title: str,
    publisher: str,
    published_at: str | None,
    body: str,
    incident_title: str | None = None,
) -> str:
    prefix = f"Incident (canonical Event subject): {incident_title}\n" if incident_title else ""
    return (
        f"{prefix}"
        f"Title: {title}\n"
        f"Publisher: {publisher}\n"
        f"published_at: {published_at or 'unknown'}\n\n"
        f"Article body:\n{body}"
    )


def parse_and_validate_extraction(
    *,
    raw: dict[str, Any],
    version_id: str,
    body: str,
    gateway: GraphGateway,
    namespace: str = "casegraph",
) -> ExtractedDocumentBundle:
    """Convert raw structured extraction JSON into validated entities, relations, and claims."""
    entities: list[ValidatedEntity] = []
    seen_ent_ids: set[str] = set()

    def _ensure_entity(etype: str, name: str) -> str:
        clean_name = _WS_RE.sub(" ", name).strip()
        etype_clean = etype if etype in ENTITY_TYPES else "Organization"
        eid = gateway.entity_id(etype_clean, clean_name)
        if eid not in seen_ent_ids:
            seen_ent_ids.add(eid)
            entities.append(ValidatedEntity(entity_id=eid, entity_type=etype_clean, name=clean_name))
        return eid

    for item in raw.get("entities") or []:
        if isinstance(item, dict) and item.get("name"):
            _ensure_entity(str(item.get("type", "Organization")), str(item["name"]))

    relations: list[ValidatedRelation] = []
    for item in raw.get("relations") or []:
        if not isinstance(item, dict):
            continue
        subj_name = str(item.get("subject_name") or item.get("from_name") or "").strip()
        obj_name = str(item.get("object_name") or item.get("to_name") or "").strip()
        pred = str(item.get("predicate") or item.get("type") or "RELATED_TO").strip().upper()
        quote = str(item.get("quote") or "").strip()
        if not subj_name or not obj_name or not quote:
            continue
        if locate_quote_span(body, quote) is None:
            continue
        subj_id = _ensure_entity(str(item.get("subject_type", "Organization")), subj_name)
        obj_id = _ensure_entity(str(item.get("object_type", "Event")), obj_name)
        relations.append(
            ValidatedRelation(
                source_id=version_id,
                subject_id=subj_id,
                predicate=pred if pred in ALL_RELATION_TYPES else "RELATED_TO",
                object_id=obj_id,
                quote=quote,
                event_time=item.get("event_time"),
            )
        )

    claims: list[ValidatedClaim] = []
    for item in raw.get("claims") or []:
        if not isinstance(item, dict):
            continue
        subj_name = str(item.get("subject_name") or "").strip()
        subj_type = str(item.get("subject_type") or "Event").strip()
        pred = str(item.get("predicate") or "").strip()
        slot_type = str(item.get("slot_type") or "attribution").strip()
        value_raw = str(item.get("value_raw") or "").strip()
        value_norm = str(item.get("value_norm") or "").strip() or normalize_slot_value(slot_type, value_raw)
        quote = str(item.get("quote") or "").strip()
        if not subj_name or not pred or not quote:
            continue
        span = locate_quote_span(body, quote)
        if span is None:
            continue
        subj_id = _ensure_entity(subj_type, subj_name)
        time_precision = str(item.get("time_precision") or "unknown").strip()
        if time_precision not in VALID_TIME_PRECISIONS:
            time_precision = "unknown"
        if slot_type not in VALID_SLOT_TYPES:
            slot_type = "attribution"
        ck = claim_key(
            namespace=namespace,
            version_id=version_id,
            subject_norm=_norm_subject(subj_id),
            predicate=pred,
            value_norm=value_norm,
            quote=quote,
        )
        claims.append(
            ValidatedClaim(
                claim_key=ck,
                version_id=version_id,
                subject_id=subj_id,
                subject_name=subj_name,
                subject_type=subj_type if subj_type in ENTITY_TYPES else "Organization",
                predicate=pred,
                slot_type=slot_type,
                value_raw=value_raw,
                value_norm=value_norm,
                attributed_to=item.get("attributed_to"),
                quote=quote,
                char_start=span[0],
                char_end=span[1],
                event_time=item.get("event_time"),
                time_precision=time_precision,
                extraction_confidence=float(item.get("confidence", 0.9) or 0.9),
            )
        )

    validate_extraction(
        version_id=version_id,
        body=body,
        entities=entities,
        relations=relations,
        claims=claims,
    )
    return ExtractedDocumentBundle(
        version_id=version_id,
        entities=entities,
        relations=relations,
        claims=claims,
    )


def extract_document(
    *,
    llm: JSONLLMClient,
    gateway: GraphGateway,
    version_id: str,
    title: str,
    publisher: str,
    published_at: str | None,
    body: str,
    namespace: str = "casegraph",
    incident_title: str | None = None,
) -> ExtractedDocumentBundle:
    prompt = build_extraction_prompt(
        title=title,
        publisher=publisher,
        published_at=published_at,
        body=body,
        incident_title=incident_title,
    )
    raw = llm.complete_json(system=EXTRACT_SYSTEM_PROMPT, user=prompt)
    return parse_and_validate_extraction(
        raw=raw,
        version_id=version_id,
        body=body,
        gateway=gateway,
        namespace=namespace,
    )


def _recompute_incident_clusters(store: EvidenceStore) -> None:
    all_inc = store.execute(
        "SELECT dv.version_id, dv.content_hash, dv.body, dv.published_at "
        "FROM document_versions dv JOIN documents d ON d.document_id = dv.document_id "
        "WHERE d.corpus = 'incident'"
    ).fetchall()
    clusters = build_clusters(
        [
            DedupItem(
                version_id=r["version_id"],
                content_hash=r["content_hash"],
                text=r["body"],
                published_at=r["published_at"],
            )
            for r in all_inc
        ]
    )
    store.execute(
        "DELETE FROM dedup_clusters WHERE version_id IN ("
        "SELECT dv.version_id FROM document_versions dv JOIN documents d ON d.document_id = dv.document_id "
        "WHERE d.corpus = 'incident')"
    )
    for cl in clusters:
        for member in cl.members:
            store.execute(
                "INSERT OR REPLACE INTO dedup_clusters(cluster_id, version_id, role, similarity) VALUES (?,?,?,?)",
                (cl.cluster_id, member.version_id, member.role, member.similarity),
            )
    store.commit()


async def ingest_batch(
    *,
    store: EvidenceStore,
    gateway: GraphGateway,
    articles: list[dict[str, Any]],
    known_at: str,
    profile: str = "incident",
    llm: JSONLLMClient | None = None,
    seed_extractions: dict[str, dict[str, Any]] | None = None,
    incident_title: str | None = None,
    chunk_size: int = 512,
    overlap: int = 64,
    namespace: str = "casegraph",
    prompt_version: str = EXTRACT_PROMPT_VERSION,
    extract_concurrency: int | None = None,
    max_llm_calls: int | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_item_done: Callable[[str, str, str | None, str | None, int], None] | None = None,
    before_llm_call: Callable[[str, str, str, str], Any] | None = None,
    on_llm_usage: Callable[[str, str | None, str, int, int, Any], None] | None = None,
    on_llm_abort: Callable[[Any], None] | None = None,
    graph_lock: asyncio.Lock | None = None,
    fail_on_item_error: bool = False,
) -> dict[str, Any]:
    """Idempotently ingest a batch of arbitrary articles into L1 + L2 under one ``known_at``.

    - L1 is append-only (never updates/deletes existing document/version/passage rows).
    - LLM extraction runs concurrently under ``extract_concurrency`` semaphore.
    - Graph writes and SQLite claim commits run serially under ``graph_lock``.
    """
    now = datetime.now(UTC).isoformat(timespec="seconds")
    concurrency = extract_concurrency or max(
        1, int(os.environ.get("CASEGRAPH_EXTRACT_CONCURRENCY", "6") or "6")
    )

    # 1. Register L1 documents, versions, passages (append-only).
    prepared: list[tuple[str, dict[str, Any], str, str, str, str]] = []
    for idx, art in enumerate(articles):
        item_ref = str(art.get("item_ref") or f"item-{idx}")
        url = resolve_canonical_url(art)
        doc_id = document_id_from_url(url)
        norm_body = normalize_body(str(art["body"]))
        c_hash = content_hash(norm_body)
        ver_id = version_id_for(doc_id, c_hash)

        prior = store.execute(
            "SELECT version_id FROM document_versions WHERE document_id = ? AND version_id != ?",
            (doc_id, ver_id),
        ).fetchall()
        supersedes = prior[-1][0] if prior else None

        store.execute(
            "INSERT OR IGNORE INTO documents(document_id, canonical_url, publisher, title, corpus, author) "
            "VALUES (?,?,?,?,?,?)",
            (doc_id, url, art["publisher"], art["title"], "incident", art.get("author")),
        )
        store.execute(
            "INSERT OR IGNORE INTO document_versions"
            "(version_id, document_id, content_hash, body, published_at, retrieved_at, supersedes_version) "
            "VALUES (?,?,?,?,?,?,?)",
            (ver_id, doc_id, c_hash, norm_body, art.get("published_at"), art.get("retrieved_at") or now, supersedes),
        )
        if supersedes:
            store.execute(
                "UPDATE claims SET state = 'orphaned' WHERE version_id = ?",
                (supersedes,),
            )

        existing_passages = store.execute(
            "SELECT 1 FROM passages WHERE version_id = ? LIMIT 1", (ver_id,)
        ).fetchone()
        if not existing_passages:
            page_spans = art.get("page_spans")
            if isinstance(page_spans, list) and page_spans:
                next_ord = 0
                for p_span in page_spans:
                    p_num = int(p_span["page"])
                    p_start = int(p_span["char_start"])
                    p_end = int(p_span["char_end"])
                    slice_text = norm_body[p_start:p_end]
                    for chunk in chunk_text(slice_text, chunk_size=chunk_size, overlap=overlap):
                        pid = f"{ver_id[:16]}:{next_ord}"
                        store.execute(
                            "INSERT INTO passages(passage_id, version_id, ordinal, char_start, char_end, text, page) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (
                                pid,
                                ver_id,
                                next_ord,
                                p_start + chunk.char_start,
                                p_start + chunk.char_end,
                                chunk.text,
                                p_num,
                            ),
                        )
                        next_ord += 1
            else:
                for chunk in chunk_text(norm_body, chunk_size=chunk_size, overlap=overlap):
                    pid = f"{ver_id[:16]}:{chunk.ordinal}"
                    store.execute(
                        "INSERT INTO passages(passage_id, version_id, ordinal, char_start, char_end, text) "
                        "VALUES (?,?,?,?,?,?)",
                        (pid, ver_id, chunk.ordinal, chunk.char_start, chunk.char_end, chunk.text),
                    )
        prepared.append((item_ref, art, url, doc_id, ver_id, norm_body))

    _recompute_incident_clusters(store)

    # 2. Separate already-committed versions from pending items.
    pending: list[tuple[str, dict[str, Any], str, str, str, str]] = []
    skipped = 0
    for row in prepared:
        item_ref, _art, _url, _doc_id, ver_id, _norm_body = row
        already = store.execute(
            "SELECT run_id FROM ingestion_runs WHERE version_id = ? AND status = 'committed'",
            (ver_id,),
        ).fetchone()
        if already:
            skipped += 1
            if on_item_done is not None:
                on_item_done(item_ref, "skipped", None, ver_id, 0)
        else:
            pending.append(row)

    sem = asyncio.Semaphore(concurrency)
    budget_lock = asyncio.Lock()
    local_graph_lock = graph_lock or asyncio.Lock()
    llm_calls_used = 0
    committed = 0
    failed = 0
    claims_written = 0
    item_errors: dict[str, str] = {}
    abort_exc: Exception | None = None

    async def _process_one(item_ref: str, art: dict[str, Any], url: str, ver_id: str, norm_body: str) -> None:
        nonlocal llm_calls_used, committed, failed, claims_written, abort_exc
        if abort_exc is not None:
            return
        if cancel_check is not None and cancel_check():
            abort_exc = JobCancelledError("cancelled")
            return

        run_id = f"{profile}:{ver_id[:12]}:{uuid.uuid4().hex[:8]}"
        model_name = llm.model if llm is not None else "seed"
        store.execute(
            "INSERT INTO ingestion_runs"
            "(run_id, version_id, profile, status, attempts, model, prompt_version, known_at, started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, ver_id, profile, "running", 1, model_name, prompt_version, known_at, now),
        )
        store.commit()

        item_calls = 0
        try:
            if seed_extractions and url in seed_extractions:
                bundle = parse_and_validate_extraction(
                    raw=seed_extractions[url],
                    version_id=ver_id,
                    body=norm_body,
                    gateway=gateway,
                    namespace=namespace,
                )
            elif llm is not None:
                cache_key_str = f"extract|{prompt_version}|{llm.model}|{ver_id}"
                cached_row = store.execute(
                    "SELECT response FROM llm_cache WHERE cache_key = ?", (cache_key_str,)
                ).fetchone()
                if cached_row is not None:
                    raw_json = json.loads(cached_row["response"])
                    bundle = parse_and_validate_extraction(
                        raw=raw_json,
                        version_id=ver_id,
                        body=norm_body,
                        gateway=gateway,
                        namespace=namespace,
                    )
                else:
                    async with sem:
                        if cancel_check is not None and cancel_check():
                            raise JobCancelledError("cancelled")
                        prompt = build_extraction_prompt(
                            title=str(art["title"]),
                            publisher=str(art["publisher"]),
                            published_at=art.get("published_at"),
                            body=norm_body,
                            incident_title=incident_title,
                        )
                        res_tok = (
                            before_llm_call("extract", llm.model, EXTRACT_SYSTEM_PROMPT, prompt)
                            if before_llm_call is not None
                            else None
                        )
                        try:
                            async with budget_lock:
                                if max_llm_calls is not None and llm_calls_used >= max_llm_calls:
                                    raise BudgetExceededError("budget_exceeded")
                                llm_calls_used += 1
                                item_calls += 1

                            if hasattr(llm, "complete_json_with_usage"):
                                raw_json, in_tok, out_tok = await asyncio.to_thread(
                                    llm.complete_json_with_usage,  # type: ignore[attr-defined]
                                    system=EXTRACT_SYSTEM_PROMPT,
                                    user=prompt,
                                )
                            else:
                                raw_json = await asyncio.to_thread(
                                    llm.complete_json, system=EXTRACT_SYSTEM_PROMPT, user=prompt
                                )
                                in_tok = _estimate_tokens_fallback(EXTRACT_SYSTEM_PROMPT + "\n" + prompt)
                                out_tok = _estimate_tokens_fallback(json.dumps(raw_json))
                        except Exception:
                            if on_llm_abort is not None and res_tok is not None:
                                on_llm_abort(res_tok)
                            raise

                        if on_llm_usage is not None:
                            on_llm_usage("extract", ver_id, llm.model, in_tok, out_tok, res_tok)
                    bundle = parse_and_validate_extraction(
                        raw=raw_json,
                        version_id=ver_id,
                        body=norm_body,
                        gateway=gateway,
                        namespace=namespace,
                    )
                    store.execute(
                        "INSERT OR REPLACE INTO llm_cache(cache_key, response, model, created_at) "
                        "VALUES (?,?,?,?)",
                        (cache_key_str, json.dumps(raw_json), llm.model, datetime.now(UTC).isoformat(timespec="seconds")),
                    )
                    store.commit()
            else:
                raise RuntimeError(f"No llm client or seed extraction available for {url}")

            async def _commit_l2() -> int:
                await gateway.insert_text(
                    norm_body,
                    source_id=ver_id,
                    metadata={
                        "publisher": art["publisher"],
                        "published_at": art.get("published_at"),
                        "title": art["title"],
                        "known_at": known_at,
                    },
                    facts=bundle.to_insert_facts_payload(),
                )
                n_claims = 0
                for cl in bundle.claims:
                    store.execute(
                        "INSERT OR REPLACE INTO claims("
                        "claim_key, version_id, run_id, subject_id, predicate, slot_type, "
                        "value_raw, value_norm, attributed_to, quote, char_start, char_end, "
                        "event_time, time_precision, extraction_confidence, state"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            cl.claim_key,
                            cl.version_id,
                            run_id,
                            cl.subject_id,
                            cl.predicate,
                            cl.slot_type,
                            cl.value_raw,
                            cl.value_norm,
                            cl.attributed_to,
                            cl.quote,
                            cl.char_start,
                            cl.char_end,
                            cl.event_time,
                            cl.time_precision,
                            cl.extraction_confidence,
                            "active",
                        ),
                    )
                    n_claims += 1
                store.execute(
                    "UPDATE ingestion_runs SET status = 'committed', finished_at = ? WHERE run_id = ?",
                    (datetime.now(UTC).isoformat(timespec="seconds"), run_id),
                )
                store.commit()
                return n_claims

            async with local_graph_lock:
                written = await _commit_l2()

            claims_written += written
            committed += 1
            if on_item_done is not None:
                on_item_done(item_ref, "committed", None, ver_id, item_calls)

        except (BudgetExceededError, UnknownModelPriceError, JobCancelledError) as exc:
            store.execute(
                "UPDATE ingestion_runs SET status = 'failed', error = ?, finished_at = ? WHERE run_id = ?",
                (str(exc), datetime.now(UTC).isoformat(timespec="seconds"), run_id),
            )
            store.commit()
            if on_item_done is not None:
                on_item_done(
                    item_ref,
                    "cancelled" if isinstance(exc, JobCancelledError) else "failed",
                    str(exc),
                    ver_id,
                    item_calls,
                )
            abort_exc = exc
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            store.execute(
                "UPDATE ingestion_runs SET status = 'failed', error = ?, finished_at = ? WHERE run_id = ?",
                (err_msg, datetime.now(UTC).isoformat(timespec="seconds"), run_id),
            )
            store.commit()
            failed += 1
            item_errors[item_ref] = err_msg
            if on_item_done is not None:
                on_item_done(item_ref, "failed", err_msg, ver_id, item_calls)
            if fail_on_item_error:
                abort_exc = exc

    if pending:
        await asyncio.gather(*(_process_one(r[0], r[1], r[2], r[4], r[5]) for r in pending))

    if committed > 0:
        _recompute_incident_clusters(store)

    if abort_exc is not None:
        raise abort_exc

    return {
        "committed": committed,
        "skipped": skipped,
        "failed": failed,
        "claims_written": claims_written,
        "llm_calls_used": llm_calls_used,
        "errors": item_errors,
        "known_at": known_at,
    }


async def ingest_incident_manifest(
    *,
    store: EvidenceStore,
    gateway: GraphGateway,
    manifest_path: str | Path,
    llm: JSONLLMClient | None = None,
    seed_extractions: dict[str, dict[str, Any]] | None = None,
    batches: list[str] | None = None,
    chunk_size: int = 512,
    overlap: int = 64,
    namespace: str = "casegraph",
    prompt_version: str = EXTRACT_PROMPT_VERSION,
    graph_lock: asyncio.Lock | None = None,
) -> dict[str, Any]:
    """Idempotently ingest staged batches from an incident manifest into L1 + L2."""
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    batch_meta = {b["batch_id"]: b for b in manifest["batches"]}
    selected_batches = set(batches) if batches is not None else set(batch_meta.keys())

    committed = 0
    skipped = 0
    claims_written = 0
    for batch_id in sorted(selected_batches):
        batch_arts = [a for a in manifest["articles"] if a["batch_id"] == batch_id]
        if not batch_arts:
            continue
        res = await ingest_batch(
            store=store,
            gateway=gateway,
            articles=batch_arts,
            known_at=batch_meta[batch_id]["known_at"],
            profile=f"incident:{batch_id}",
            llm=llm,
            seed_extractions=seed_extractions,
            incident_title=manifest.get("title"),
            chunk_size=chunk_size,
            overlap=overlap,
            namespace=namespace,
            prompt_version=prompt_version,
            graph_lock=graph_lock,
            fail_on_item_error=True,
        )
        committed += res["committed"]
        skipped += res["skipped"]
        claims_written += res["claims_written"]

    return {
        "committed": committed,
        "skipped": skipped,
        "claims_written": claims_written,
        "batches": sorted(selected_batches),
    }
