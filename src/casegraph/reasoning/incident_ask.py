"""Shared incident Q&A pipeline using L1 passages, L2 graph, packer, answerer, and verifier."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from casegraph.config import require_api_key
from casegraph.ingestion.extract import _strip_json_fences
from casegraph.ingestion.validate import locate_quote_span
from casegraph.reasoning.answer import PROMPT, Answer, Answerer, context_hash
from casegraph.reasoning.answerability import AnswerabilityGate
from casegraph.reasoning.independence import summarize_independence
from casegraph.reasoning.snapshot import claims_at_snapshot, list_snapshots
from casegraph.reasoning.verify import CitedClaim, verify_claims
from casegraph.retrieval.bm25 import BM25Retriever
from casegraph.retrieval.fusion import FusionRetriever, by_document
from casegraph.retrieval.graph import GraphRetriever
from casegraph.retrieval.packer import pack_candidates
from casegraph.retrieval.protocol import PassageRecord, RetrievalRequest
from casegraph.storage.cache import cache_key
from casegraph.storage.sqlite import EvidenceStore
from casegraph.workspaces.costs import estimate_tokens

INCIDENT_ASK_PROMPT_VERSION = "incident-ask-v1"

INCIDENT_ASK_PROMPT = """You answer investigative case questions using ONLY the numbered evidence passages below. Attribute claims to the sources cleanly and never assert beyond the passages.
Return a single JSON object with these exact keys:
  "answer": concise, attributed answer directly grounded in the passages (1-3 sentences max; use "Insufficient information." only when status is "insufficient").
  "status": one of "supported", "partially_supported", "insufficient":
    - "supported": the passages directly establish the full answer.
    - "partially_supported": the passages verify relevant facts, attributions, or partial context for the question, even if some detail remains unconfirmed (e.g. an ongoing investigation, general background rather than a specific entity, or partial roles). Summarize only what is verified and put what remains unconfirmed in "unknowns".
    - "insufficient": the passages contain no relevant evidence addressing the question (set "answer" to "Insufficient information." and "claims" to []).
  "claims": list of {"text", "document_id", "quote", "published_at"} where every "quote" is copied verbatim from a passage and "document_id" matches that passage's header (empty list [] only when status is "insufficient").
  "unknowns": list of specific gaps or unconfirmed details not established by the passages."""


def _product_llm_answer(answerer: Answerer, question: str, packed: Any) -> Answer:
    """Invoke live product Q&A prompt with 2048-token cap and isolated DiskCache key."""
    import litellm

    key = cache_key(
        answerer.model,
        INCIDENT_ASK_PROMPT_VERSION,
        question,
        context_hash(packed.context_text),
    )
    cached = answerer.cache.get(key)
    if cached is not None:
        claims = [CitedClaim(**c) for c in cached.get("claims", []) if isinstance(c, dict)]
        return Answer(
            answer=cached.get("answer", ""),
            status=cached.get("status", "insufficient"),
            claims=claims,
            graph_path=cached.get("graph_path", []),
            independence=cached.get("independence"),
            unknowns=cached.get("unknowns", []),
            model=cached.get("model", ""),
            cost_usd=float(cached.get("cost_usd", 0.0) or 0.0),
            cached=True,
        )

    require_api_key(f"Answerer (mode=llm, model={answerer.model})", model=answerer.model)
    extra = {"drop_params": True} if answerer.model.startswith("gemini/") else {}
    resp = litellm.completion(
        model=answerer.model,
        messages=[
            {"role": "system", "content": INCIDENT_ASK_PROMPT},
            {"role": "user", "content": f"{packed.context_text}\n\nQuestion: {question}"},
        ],
        temperature=0,
        max_tokens=2048,
        response_format={"type": "json_object"},
        **extra,
    )
    content = _strip_json_fences(resp.choices[0].message.content or "")
    cost = float(getattr(resp, "_hidden_params", {}).get("response_cost", 0.0) or 0.0)
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        ans = Answer(
            answer="Insufficient information.",
            status="insufficient",
            claims=[],
            unknowns=["LLM returned unparseable JSON"],
            model=answerer.model,
            cost_usd=cost,
        )
    else:
        claims = [
            CitedClaim(
                text=c.get("text", ""),
                document_id=c.get("document_id", ""),
                quote=c.get("quote", ""),
                published_at=c.get("published_at"),
            )
            for c in data.get("claims", [])
            if isinstance(c, dict)
        ]
        ans = Answer(
            answer=str(data.get("answer", "")),
            status=str(data.get("status", "insufficient")),
            claims=claims,
            graph_path=list(data.get("graph_path", [])),
            unknowns=list(data.get("unknowns", [])),
            model=answerer.model,
            cost_usd=cost,
        )
    payload = asdict(ans)
    payload["claims"] = [asdict(c) for c in ans.claims]
    answerer.cache.set(key, payload, model=answerer.model)
    return ans


def load_incident_records(store: EvidenceStore, *, known_at: str | None = None) -> list[PassageRecord]:
    """Load incident passages filtered to versions committed by ``known_at``."""
    sql = """
        SELECT p.passage_id, p.version_id, p.ordinal, p.char_start, p.char_end, p.text,
               d.document_id, d.publisher, d.title, d.corpus, dv.published_at
        FROM passages p
        JOIN document_versions dv ON dv.version_id = p.version_id
        JOIN documents d ON d.document_id = dv.document_id
        JOIN ingestion_runs ir ON ir.version_id = dv.version_id
        WHERE d.corpus = 'incident' AND ir.status = 'committed'
          AND NOT EXISTS (
              SELECT 1 FROM document_versions dv2
              JOIN ingestion_runs ir2 ON ir2.version_id = dv2.version_id
              WHERE dv2.supersedes_version = dv.version_id
                AND ir2.status = 'committed'
          )
    """
    params: tuple[Any, ...] = ()
    if known_at is not None:
        sql += " AND ir.known_at <= ?"
        params = (known_at,)
    sql += " ORDER BY d.document_id, p.ordinal"

    rows = store.execute(sql, params).fetchall()
    return [
        PassageRecord(
            passage_id=r["passage_id"],
            version_id=r["version_id"],
            document_id=r["document_id"],
            ordinal=int(r["ordinal"]),
            char_start=int(r["char_start"]),
            char_end=int(r["char_end"]),
            text=r["text"],
            publisher=r["publisher"],
            published_at=r["published_at"],
            corpus=r["corpus"],
        )
        for r in rows
    ]


async def ask_incident(
    *,
    store: EvidenceStore,
    gateway: Any = None,
    answerer: Answerer,
    question: str,
    known_at: str | None = None,
    as_of: str | None = None,
    budget_tokens: int = 4000,
    max_documents: int = 5,
    bfs_depth: int = 2,
    before_llm_call: Callable[[str, str, str, str], Any] | None = None,
    on_llm_usage: Callable[[str, str | None, str, int, int, Any, float | None], None] | None = None,
    on_llm_abort: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Answer an incident question at an optional snapshot (known_at) and event date (as_of)."""
    records = load_incident_records(store, known_at=known_at)
    if not records:
        return {
            "answer": "Insufficient information.",
            "status": "insufficient",
            "answer_mode": answerer.mode,
            "claims": [],
            "rejected_claims": [],
            "graph_path": [],
            "independence": asdict(summarize_independence(store, [])),
            "unknowns": ["No incident documents committed at this snapshot."],
            "broken_chain": {"ungrounded_terms": [], "reason": "empty snapshot"},
            "confidence_signals": {
                "retrieval": {"documents_packed": 0, "top_score": 0.0},
                "extraction": {"mean_confidence": None},
                "source": {"articles": 0, "independent_clusters": 0},
                "support": {"verified_claims": 0, "rejected_claims": 0},
            },
            "passages": [],
        }

    bm25 = BM25Retriever(records)
    if gateway is not None:
        doc_to_ver = {r.document_id: r.version_id for r in records}
        # SelfGraph source_id == version_id for incident docs
        source_map = {v: v for v in doc_to_ver.values()}
        graph_ret = GraphRetriever(gateway, records, source_map=source_map, depth=bfs_depth)
        retriever: Any = FusionRetriever("D+BM25", [bm25, graph_ret], k=60, key=by_document)
    else:
        retriever = bm25

    cands = await retriever.retrieve(
        RetrievalRequest(query=question, query_id="ask", top_k=20, as_of=as_of, known_at=known_at)
    )
    origin_map = store.origin_by_document(corpus="incident")
    packed = pack_candidates(
        cands,
        budget_tokens=budget_tokens,
        include_header=True,
        origin_by_document=origin_map,
        max_documents=max_documents,
    )

    use_product_prompt = answerer.mode == "llm" and getattr(answerer, "_completion_fn", None) is None
    effective_model = answerer.model if answerer.mode == "llm" else "stub"
    ask_pv = INCIDENT_ASK_PROMPT_VERSION if use_product_prompt else answerer.prompt_version
    ask_sys = INCIDENT_ASK_PROMPT if use_product_prompt else PROMPT
    ask_ck = cache_key(
        effective_model, ask_pv, question, context_hash(packed.context_text)
    )
    will_call_llm = answerer.mode == "llm" and answerer.cache.get(ask_ck) is None
    user_prompt = f"{packed.context_text}\n\nQuestion: {question}"
    res_tok = (
        before_llm_call("ask", effective_model, ask_sys, user_prompt)
        if (will_call_llm and before_llm_call is not None)
        else None
    )
    try:
        if use_product_prompt:
            answer = _product_llm_answer(answerer, question, packed)
        else:
            answer = answerer.answer(question, packed, system_id="incident")
    except Exception:
        if on_llm_abort is not None and res_tok is not None:
            on_llm_abort(res_tok)
        raise

    if will_call_llm and not answer.cached and on_llm_usage is not None:
        in_tok = estimate_tokens(ask_sys + "\n" + user_prompt)
        out_raw = json.dumps(
            {
                "answer": answer.answer,
                "status": answer.status,
                "claims": [{"text": c.text, "quote": c.quote} for c in answer.claims],
                "unknowns": answer.unknowns,
            }
        )
        out_tok = estimate_tokens(out_raw)
        reported_cost = float(answer.cost_usd) if getattr(answer, "cost_usd", 0.0) > 0 else None
        on_llm_usage(
            "ask",
            None,
            answer.model or effective_model,
            in_tok,
            out_tok,
            res_tok,
            reported_cost,
        )
    passages_by_doc: dict[str, list[str]] = {}
    for p in packed.passages:
        passages_by_doc.setdefault(p.document_id, []).append(p.text)

    verified = verify_claims(
        answer.claims,
        passages_by_doc=passages_by_doc,
        known_document_ids={r.document_id for r in records},
        prior_status=answer.status,
    )

    gate = AnswerabilityGate(enabled=True, max_missing=2)
    gate_report = gate.evaluate(question, packed)
    final_status = verified.status
    if gate_report.insufficient and final_status == "supported":
        final_status = "partially_supported" if verified.ok_claims else "insufficient"

    # Stub mode is an extractive placeholder, not a model answer: it must never
    # report "supported" (the UI also hides the VERIFIED QUOTE label for stubs).
    answer_mode = answerer.mode
    if answer_mode != "llm" and final_status == "supported":
        final_status = "partially_supported" if verified.ok_claims else "insufficient"

    # Enrich verified claims with version_id and character spans for UI document reader jumping
    doc_versions: dict[str, tuple[str, str]] = {}
    for p in packed.passages:
        if p.document_id not in doc_versions:
            row = store.execute(
                "SELECT body FROM document_versions WHERE version_id = ?", (p.version_id,)
            ).fetchone()
            if row is not None:
                doc_versions[p.document_id] = (p.version_id, str(row["body"]))
    for r in store.execute(
        "SELECT dv.document_id, dv.version_id, dv.body FROM document_versions dv "
        "JOIN documents d ON d.document_id = dv.document_id WHERE d.corpus='incident'"
    ).fetchall():
        if r["document_id"] not in doc_versions:
            doc_versions[r["document_id"]] = (str(r["version_id"]), str(r["body"]))
    enriched_claims: list[dict[str, Any]] = []
    for cl in verified.ok_claims:
        ver_id, body = doc_versions.get(cl.document_id, ("", ""))
        span = locate_quote_span(body, cl.quote)
        enriched_claims.append(
            {
                "text": cl.text,
                "document_id": cl.document_id,
                "version_id": ver_id or None,
                "quote": cl.quote,
                "published_at": cl.published_at,
                "char_start": span[0] if span else None,
                "char_end": span[1] if span else None,
                "verified": True,
            }
        )

    cited_docs = [c.document_id for c in verified.ok_claims] or list(dict.fromkeys(packed.document_ids))
    indep = summarize_independence(store, cited_docs)

    snaps = list_snapshots(store)
    eff_known_at = known_at or (snaps[-1].known_at if snaps else None)
    snap_claims = claims_at_snapshot(store, eff_known_at, as_of=as_of) if eff_known_at else []
    confs = [c.extraction_confidence for c in snap_claims if c.extraction_confidence is not None]
    mean_ext_conf = (sum(confs) / len(confs)) if confs else None

    broken_chain = None
    if final_status == "insufficient":
        if gate_report.insufficient and gate_report.missing:
            broken_chain = {
                "ungrounded_terms": list(gate_report.missing),
                "reason": "; ".join(gate_report.reasons),
            }
        elif verified.rejected:
            broken_chain = {
                "ungrounded_terms": [],
                "reason": "Cited claims could not be verified in the retrieved passages.",
            }

    top_score = max((p.score for p in packed.passages), default=0.0)
    final_answer = (
        "Insufficient information."
        if final_status == "insufficient" or not answer.answer
        else answer.answer
    )

    unknowns_out = list(answer.unknowns)
    if final_status == "insufficient":
        for r in gate_report.reasons:
            if r not in unknowns_out:
                unknowns_out.append(r)

    return {
        "answer": final_answer,
        "status": final_status,
        "answer_mode": answer_mode,
        "claims": enriched_claims,
        "rejected_claims": [
            {"text": rc.text, "document_id": rc.document_id, "quote": rc.quote, "reason": reason}
            for rc, reason in verified.rejected
        ],
        "graph_path": answer.graph_path or [p.header for p in packed.passages[:3]],
        "independence": asdict(indep),
        "unknowns": unknowns_out,
        "broken_chain": broken_chain,
        "confidence_signals": {
            "retrieval": {"documents_packed": len(set(packed.document_ids)), "top_score": round(top_score, 4)},
            "extraction": {"mean_confidence": round(mean_ext_conf, 3) if mean_ext_conf is not None else None},
            "source": {"articles": indep.article_count, "independent_clusters": indep.independent_cluster_count},
            "support": {"verified_claims": len(verified.ok_claims), "rejected_claims": len(verified.rejected)},
        },
        "passages": [
            {
                "document_id": p.document_id,
                "version_id": p.version_id,
                "publisher": p.publisher,
                "published_at": p.published_at,
                "text": p.text,
            }
            for p in packed.passages
        ],
    }
