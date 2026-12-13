"""Structured claim & relation extraction + idempotent incident ingestion (Step B).

Uses a pluggable JSON LLM client so unit tests run offline with a fake client,
while production uses the pinned OpenAI model (`gpt-4o-mini`, temperature 0)
with `published_at` supplied in the prompt for relative-date resolution.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from casegraph.config import require_api_key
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

EXTRACT_PROMPT_VERSION = "extract-v2"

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
      "subject_name": "canonical subject entity name (keep consistent across articles, e.g. Gantry Crane 4, Port Meridian)",
      "predicate": "concise_snake_case_attribute (e.g. damaged_containers_count, estimated_loss, collapse_time, reported_cause, hazardous_cargo_status, berth_capacity)",
      "slot_type": "numeric|temporal|attribution|entity",
      "value_raw": "raw value phrase from text",
      "value_norm": "normalized value (e.g. 14:containers, usd:4200000, 2026-11-04T06:15:00Z, 12:berths)",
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
3. If an "Incident" context line is given, use that exact Event name (subject_type="Event") for claims about the overall incident (counts, damages, collapse/event time, cause, hazardous cargo) so claims across articles resolve to the same subject.
4. Resolve relative dates ("yesterday", "today", "last week") against the provided published_at timestamp and set time_precision accordingly.
5. Extract every numeric figure, timestamp, and attributed statement (especially conflicting or corrected figures) into "claims".
6. Never invent facts not stated in the article body."""

_NUM_RE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*(million|billion|thousand|percent|%|containers|km|m|kg|knots)?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


class JSONLLMClient(Protocol):
    """Minimal JSON-returning LLM client interface (fakeable in tests)."""

    model: str

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        ...


class LitellmJSONClient:
    """Production JSON LLM client via litellm (temperature 0; requires provider API key)."""

    def __init__(self, model: str = "gpt-4o-mini", *, max_tokens: int = 1024) -> None:
        require_api_key(f"LitellmJSONClient ({model})", model=model)
        self.model = model
        self.max_tokens = max_tokens

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        import litellm

        require_api_key(f"LitellmJSONClient ({self.model})", model=self.model)
        extra: dict[str, Any] = {"drop_params": True} if self.model.startswith("gemini/") else {}
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                resp = litellm.completion(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    temperature=0,
                    max_tokens=self.max_tokens,
                    response_format={"type": "json_object"},
                    **extra,
                )
                break
            except Exception as exc:
                last_exc = exc
                status = getattr(exc, "status_code", None)
                msg = str(exc).lower()
                transient = (
                    status in (429, 500, 502, 503, 504)
                    or "503" in msg
                    or "429" in msg
                    or "unavailable" in msg
                )
                if not transient or attempt == 4:
                    raise
                time.sleep(min(8.0, 0.75 * (2**attempt)))
        else:  # pragma: no cover
            raise last_exc  # type: ignore[misc]
        raw = (resp.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`").removeprefix("json").strip()
        return json.loads(raw)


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
                return f"{scaled:g}:{unit}"
            return f"{scaled:g}"
    if slot_type == "temporal":
        return text
    return text.lower()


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
) -> dict[str, Any]:
    """Idempotently ingest staged batches from an incident manifest into L1 + L2."""
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    batch_meta = {b["batch_id"]: b for b in manifest["batches"]}
    selected_batches = set(batches) if batches is not None else set(batch_meta.keys())

    articles = [a for a in manifest["articles"] if a["batch_id"] in selected_batches]
    now = datetime.now(UTC).isoformat(timespec="seconds")

    # 1. Register L1 documents, versions, passages, and recompute dedup clusters across incident corpus.
    version_rows: list[tuple[dict[str, Any], str, str, str]] = []
    for art in articles:
        doc_id = document_id_from_url(art["canonical_url"])
        norm_body = normalize_body(art["body"])
        c_hash = content_hash(norm_body)
        ver_id = version_id_for(doc_id, c_hash)

        prior = store.execute(
            "SELECT version_id FROM document_versions WHERE document_id = ? AND version_id != ?",
            (doc_id, ver_id),
        ).fetchall()
        supersedes = prior[-1][0] if prior else None

        store.execute(
            "INSERT OR IGNORE INTO documents(document_id, canonical_url, publisher, title, corpus) "
            "VALUES (?,?,?,?,?)",
            (doc_id, art["canonical_url"], art["publisher"], art["title"], "incident"),
        )
        store.execute(
            "INSERT OR IGNORE INTO document_versions"
            "(version_id, document_id, content_hash, body, published_at, retrieved_at, supersedes_version) "
            "VALUES (?,?,?,?,?,?,?)",
            (ver_id, doc_id, c_hash, norm_body, art.get("published_at"), now, supersedes),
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
            for chunk in chunk_text(norm_body, chunk_size=chunk_size, overlap=overlap):
                pid = f"{ver_id[:16]}:{chunk.ordinal}"
                store.execute(
                    "INSERT INTO passages(passage_id, version_id, ordinal, char_start, char_end, text) "
                    "VALUES (?,?,?,?,?,?)",
                    (pid, ver_id, chunk.ordinal, chunk.char_start, chunk.char_end, chunk.text),
                )
        version_rows.append((art, doc_id, ver_id, norm_body))

    # Recompute dedup clusters across all registered incident document versions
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

    # 2. Extract + validate + commit claims & SelfGraph insert.facts idempotently
    committed = 0
    skipped = 0
    claims_written = 0
    for art, _doc_id, ver_id, norm_body in version_rows:
        already = store.execute(
            "SELECT run_id FROM ingestion_runs WHERE version_id = ? AND status = 'committed'",
            (ver_id,),
        ).fetchone()
        if already:
            skipped += 1
            continue

        b_info = batch_meta[art["batch_id"]]
        known_at = b_info["known_at"]
        run_id = f"{art['batch_id']}:{ver_id[:12]}:{uuid.uuid4().hex[:8]}"
        model_name = llm.model if llm is not None else "seed"
        store.execute(
            "INSERT INTO ingestion_runs"
            "(run_id, version_id, profile, status, attempts, model, prompt_version, known_at, started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, ver_id, f"incident:{art['batch_id']}", "running", 1, model_name, prompt_version, known_at, now),
        )
        store.commit()

        try:
            if seed_extractions and art["canonical_url"] in seed_extractions:
                bundle = parse_and_validate_extraction(
                    raw=seed_extractions[art["canonical_url"]],
                    version_id=ver_id,
                    body=norm_body,
                    gateway=gateway,
                    namespace=namespace,
                )
            elif llm is not None:
                bundle = extract_document(
                    llm=llm,
                    gateway=gateway,
                    version_id=ver_id,
                    title=art["title"],
                    publisher=art["publisher"],
                    published_at=art.get("published_at"),
                    body=norm_body,
                    namespace=namespace,
                    incident_title=manifest.get("title"),
                )
            else:
                raise RuntimeError(f"No llm client or seed extraction available for {art['canonical_url']}")

            # Write document text + explicit-id facts into SelfGraph
            await gateway.insert_text(
                norm_body,
                source_id=ver_id,
                metadata={
                    "publisher": art["publisher"],
                    "published_at": art.get("published_at"),
                    "title": art["title"],
                    "batch_id": art["batch_id"],
                    "known_at": known_at,
                },
                facts=bundle.to_insert_facts_payload(),
            )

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
                claims_written += 1

            store.execute(
                "UPDATE ingestion_runs SET status = 'committed', finished_at = ? WHERE run_id = ?",
                (datetime.now(UTC).isoformat(timespec="seconds"), run_id),
            )
            store.commit()
            committed += 1
        except Exception as exc:
            store.execute(
                "UPDATE ingestion_runs SET status = 'failed', error = ?, finished_at = ? WHERE run_id = ?",
                (f"{type(exc).__name__}: {exc}", datetime.now(UTC).isoformat(timespec="seconds"), run_id),
            )
            store.commit()
            raise

    return {
        "committed": committed,
        "skipped": skipped,
        "claims_written": claims_written,
        "batches": sorted(selected_batches),
    }
