"""Evaluation runner: six retrieval systems, one answer model, MultiHop-RAG (§8).

Imports the shared retrieval, answerer, verifier and metrics — never reimplements
them (repository rule, §10). Writes ``results/<run_id>/`` (JSONL + report.md) and
persists to SQLite.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from casegraph.config import (
    MissingCredentialsError,
    StubNotAllowedError,
    enforce_stub_policy,
    load_env,
    resolve_modes,
)
from casegraph.evaluation.gates import git_state, verify_test_split_gate
from casegraph.evaluation.ledger import DEFAULT_LEDGER_PATH, append_ledger_entry
from casegraph.evaluation.metrics import answer_correct, evidence_metrics, official_correct
from casegraph.evaluation.multihop import (
    corpus_by_url,
    gold_document_ids,
    is_null_question,
    load_corpus,
    load_qa,
)
from casegraph.evaluation.product_system import ProductRetriever, QueryCapturingGateway, pack_product
from casegraph.evaluation.report import METRIC_COLUMNS, render_report
from casegraph.evaluation.splits import build_splits, load_splits, select_split, write_splits
from casegraph.evaluation.stats import bootstrap_ci, paired_bootstrap_diff
from casegraph.graph.build import source_map_path
from casegraph.graph.gateway import GraphGateway
from casegraph.ingestion.register import register_corpus
from casegraph.reasoning.answer import Answerer
from casegraph.reasoning.answerability import AnswerabilityGate
from casegraph.reasoning.verify import verify_claims
from casegraph.retrieval.bm25 import BM25Retriever, candidate_from_record
from casegraph.retrieval.fusion import FusionRetriever, by_document
from casegraph.retrieval.graph import GraphRetriever
from casegraph.retrieval.packer import pack_candidates
from casegraph.retrieval.protocol import PassageCandidate, PassageRecord, RetrievalRequest, load_records
from casegraph.retrieval.vector import MetadataVectorRetriever, VectorRetriever, make_embedder
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore

DEFAULT_SYSTEMS = ["A", "B", "C", "E"]
GRAPH_SYSTEMS = {"D", "F", "G", "H"}
DIAGNOSTIC_ORACLE = "ORACLE"
DIAGNOSTIC_ABSTAIN = "ALWAYS-ABSTAIN"
NULL_PHRASE = "Insufficient information."

# Primary comparisons (§8.7 / PROTOCOL §4), each (a, b) read as "a - b".
PRIMARY_COMPARISONS: tuple[tuple[str, str], ...] = (
    ("D", "A"),
    ("D", "B"),
    ("D", "E"),
    ("F", "E"),
    ("C", "B"),
    # G = the CaseGraph product pipeline (BM25 + HydraDB graph fusion, same budget).
    ("G", "B"),
    ("G", "E"),
    ("G", "A"),
    # H = G + graph facts in the prompt (ablation; on dev the facts cost 0.03 Acc).
    ("G", "H"),
)


def build_comparisons(
    correct_by_system: dict[str, dict[str, float]],
    query_order: list[str],
    pairs: tuple[tuple[str, str], ...] = PRIMARY_COMPARISONS,
) -> list[dict[str, Any]]:
    """Paired bootstrap of per-question correctness for the primary comparisons.

    A difference is meaningful only if its 95% paired interval excludes zero (§8.7).
    Pairs whose systems are not both present (or lack a posted result for a question)
    are skipped.
    """
    out: list[dict[str, Any]] = []
    for a, b in pairs:
        rows_a, rows_b = correct_by_system.get(a), correct_by_system.get(b)
        if rows_a is None or rows_b is None:
            continue
        if any(qid not in rows_a or qid not in rows_b for qid in query_order):
            continue
        va = [rows_a[qid] for qid in query_order]
        vb = [rows_b[qid] for qid in query_order]
        diff, lo, hi = paired_bootstrap_diff(va, vb)
        out.append(
            {
                "a": a,
                "b": b,
                "diff": diff,
                "lo": lo,
                "hi": hi,
                "meaningful": bool(lo > 0.0 or hi < 0.0),
            }
        )
    return out


@dataclass
class QueryResult:
    run_id: str
    query_id: str
    system: str
    query_type: str
    correct: int
    recall_at_5: float
    precision_at_5: float
    mrr: float
    multi_source: float | None
    citation_precision: float | None
    citations_made: int
    abstained: int
    is_null: int
    answer: str
    status: str
    gold_documents: list[str]
    retrieved_documents: list[str]
    latency_ms: float
    cost_usd: float
    context_hash: str
    failed: int = 0
    error: str | None = None
    cached: int = 0
    attempts: int = 1
    api_attempts: int = 0
    api_successes: int = 0
    api_failures: int = 0
    api_cost_usd: float = 0.0
    # MultiHop-RAG's official (any-shared-token) scorer; secondary to strict `correct`.
    correct_official: int = 0


@dataclass
class AnswerCallStats:
    """Explicit per-call API attempt/success/failure/cache counters (never inferred)."""

    api_attempts: int = 0
    api_successes: int = 0
    api_failures: int = 0
    cache_hits: int = 0
    api_cost_usd: float = 0.0

    def merge(self, other: AnswerCallStats) -> None:
        self.api_attempts += other.api_attempts
        self.api_successes += other.api_successes
        self.api_failures += other.api_failures
        self.cache_hits += other.cache_hits
        self.api_cost_usd += other.api_cost_usd


@dataclass(frozen=True)
class RetryConfig:
    """Bounded exponential-backoff + jitter retry policy for transient LLM errors."""

    max_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 30.0
    sleep_fn: Callable[[float], Awaitable[None]] | None = None
    jitter_fn: Callable[[], float] = random.random


_NON_RETRYABLE_TOKENS = (
    "authentication",
    "unauthorized",
    "forbidden",
    "permission",
    "badrequest",
    "invalidrequest",
    "unprocessable",
    "notfound",
    "missingcredentials",
    "stubnotallowed",
)

_RETRYABLE_TOKENS = (
    "ratelimit",
    "serviceunavailable",
    "internalserver",
    "badgateway",
    "gatewaytimeout",
    "apiconnection",
    "apitimeout",
    "timeout",
    "temporarilyunavailable",
    "connecterror",
    "readtimeout",
    "writetimeout",
    "pooltimeout",
)


def is_retryable_answer_error(exc: Exception) -> bool:
    """Return True only for transient 429/5xx/network/timeout errors; fail fast on auth/config/4xx."""
    if isinstance(exc, (MissingCredentialsError, StubNotAllowedError, ValueError, TypeError, KeyError)):
        return False

    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        # 408: litellm.Timeout (a hung provider read) is transient, not a client error.
        return status in (408, 429) or 500 <= status < 600

    cls_name = type(exc).__name__.lower()
    if any(tok in cls_name for tok in _NON_RETRYABLE_TOKENS):
        return False

    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if any(tok in cls_name for tok in _RETRYABLE_TOKENS):
        return True

    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "429",
            "500",
            "502",
            "503",
            "504",
            "rate limit",
            "service unavailable",
            "temporarily unavailable",
            "timed out",
            "timeout",
            "connection reset",
            "connection aborted",
            "try again later",
        )
    )



def read_graph_build_meta(source_map_file: Path) -> dict[str, Any] | None:
    """Return the ``<source_map>_meta.json`` written by ``make build-graph``, if present."""
    meta_path = source_map_file.with_name(f"{source_map_file.stem}_meta.json")
    if not meta_path.exists():
        return None
    try:
        return json.loads(meta_path.read_text())
    except (OSError, ValueError):
        return None


async def _answer_with_retry(
    answerer: Answerer,
    query: str,
    packed: Any,
    *,
    system: str,
    retry_cfg: RetryConfig,
) -> tuple[Any | None, AnswerCallStats, Exception | None]:
    """Invoke ``answerer.answer`` with bounded retries on transient errors and explicit API accounting."""
    stats = AnswerCallStats()
    if answerer.mode != "llm":
        ans = answerer.answer(query, packed, system_id=system)
        return ans, stats, None

    max_attempts = max(1, int(retry_cfg.max_attempts))
    sleep = retry_cfg.sleep_fn or asyncio.sleep
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            # Off the event loop so concurrent questions overlap their LLM calls.
            ans = await asyncio.to_thread(answerer.answer, query, packed, system_id=system)
        except Exception as exc:
            stats.api_attempts += 1
            stats.api_failures += 1
            last_exc = exc
            if not is_retryable_answer_error(exc):
                raise
            if attempt >= max_attempts:
                return None, stats, exc
            raw_delay = min(float(retry_cfg.max_delay), float(retry_cfg.base_delay) * (2 ** (attempt - 1)))
            delay = raw_delay * (0.5 + 0.5 * float(retry_cfg.jitter_fn()))
            await sleep(delay)
        else:
            if ans.cached:
                stats.cache_hits += 1
            else:
                stats.api_attempts += 1
                stats.api_successes += 1
                stats.api_cost_usd += float(getattr(ans, "cost_usd", 0.0) or 0.0)
            return ans, stats, None

    return None, stats, last_exc


class CachedRetriever:
    """Cache retrieved candidates per query so F reuses D's graph retrieval."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.system_id = getattr(inner, "system_id", "D")
        self._cache: dict[tuple[str, str, str | None, str | None], list[PassageCandidate]] = {}

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        key = (request.query_id, request.query, request.as_of, request.known_at)
        if key not in self._cache:
            self._cache[key] = await self.inner.retrieve(request)
        return list(self._cache[key])


class OracleDiagnosticRetriever:
    """Diagnostic-only retriever that returns all passages of gold documents."""

    system_id = DIAGNOSTIC_ORACLE

    def __init__(self, records: list[PassageRecord], by_url: dict[str, Any]) -> None:
        self.by_doc: dict[str, list[PassageRecord]] = {}
        for r in records:
            self.by_doc.setdefault(r.document_id, []).append(r)
        self.by_url = by_url

    def retrieve_for_gold(self, query: str, gold_docs: list[str]) -> list[PassageCandidate]:
        q_terms = {t for t in query.lower().split() if len(t) >= 3}
        out: list[PassageCandidate] = []
        for rank_doc, doc_id in enumerate(gold_docs):
            passages = self.by_doc.get(doc_id, [])
            for r in passages:
                overlap = sum(1 for t in q_terms if t in r.text.lower()) if q_terms else 0
                score = float(len(gold_docs) - rank_doc) + 0.01 * overlap - 0.0001 * r.ordinal
                out.append(candidate_from_record(r, score, self.system_id))
        return out


def load_config(path: str | Path) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text())


def config_hash(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def git_sha() -> str | None:
    return git_state().sha


def file_hash(path: str | Path) -> str | None:
    p = Path(path)
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def build_retrievers(
    systems: list[str],
    *,
    records: list,
    embedder: Any,
    cfg: dict[str, Any],
    gateway: Any = None,
    source_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    publishers = {r.publisher for r in records if r.publisher}
    retrievers: dict[str, Any] = {}
    bm25 = BM25Retriever(records) if {"A", "E", "G", "H"} & set(systems) else None
    capturing = QueryCapturingGateway(gateway) if gateway is not None else None
    vector = VectorRetriever(records, embedder) if {"B", "C", "E", "F"} & set(systems) else None
    if "A" in systems:
        retrievers["A"] = bm25
    if "B" in systems:
        retrievers["B"] = vector
    if "C" in systems:
        retrievers["C"] = MetadataVectorRetriever(records, embedder, publishers=publishers)
    shared_graph = (
        CachedRetriever(
            GraphRetriever(
                capturing, records, source_map=source_map, depth=cfg.get("bfs_depth", 2)
            )
        )
        if (GRAPH_SYSTEMS & set(systems))
        else None
    )
    if "D" in systems:
        if gateway is None:
            raise RuntimeError("System D needs a graph; run `make build-graph` first.")
        retrievers["D"] = shared_graph
    if "E" in systems:
        retrievers["E"] = FusionRetriever("E", [bm25, vector], k=cfg.get("rrf_k", 60))
    if "F" in systems:
        if gateway is None:
            raise RuntimeError("System F needs a graph; run `make build-graph` first.")
        retrievers["F"] = FusionRetriever(
            "F", [vector, shared_graph], k=cfg.get("rrf_k", 60), key=by_document
        )
    if "G" in systems:
        if gateway is None:
            raise RuntimeError("System G needs a graph; run `make build-graph` first.")
        retrievers["G"] = ProductRetriever(
            FusionRetriever("G", [bm25, shared_graph], k=cfg.get("rrf_k", 60), key=by_document),
            capturing,
            records,
            include_facts=False,
        )
    if "H" in systems:
        if gateway is None:
            raise RuntimeError("System H needs a graph; run `make build-graph` first.")
        retrievers["H"] = ProductRetriever(
            FusionRetriever("H", [bm25, shared_graph], k=cfg.get("rrf_k", 60), key=by_document),
            capturing,
            records,
            include_facts=True,
        )
    return retrievers


async def _run_one(
    *,
    run_id: str,
    query_id: str,
    question: dict[str, Any],
    system: str,
    retriever: Any,
    answerer: Answerer,
    gate: AnswerabilityGate,
    cfg: dict[str, Any],
    by_url: dict[str, Any],
    known_document_ids: set[str],
    origin_map: dict[str, str],
    retry_cfg: RetryConfig | None = None,
    api_usage: AnswerCallStats | None = None,
) -> QueryResult:
    query = question["query"]
    gold_answer = question.get("answer")
    query_type = question.get("question_type", "unknown")
    is_null = is_null_question(question)
    gold_docs = gold_document_ids(question, by_url)

    request = RetrievalRequest(query=query, query_id=query_id, top_k=cfg.get("top_k", 20))
    started = time.perf_counter()
    if system == DIAGNOSTIC_ABSTAIN:
        packed = pack_candidates(
            [],
            budget_tokens=cfg.get("context_budget_tokens", 4000),
            include_header=cfg.get("passage_header", True),
            origin_by_document=origin_map,
            max_documents=cfg.get("pack_k", 5),
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        correct = int(answer_correct(NULL_PHRASE, gold_answer) if gold_answer is not None else False)
        correct_official = int(official_correct(NULL_PHRASE, gold_answer) if gold_answer is not None else False)
        metrics = evidence_metrics([], gold_docs, k=5)
        return QueryResult(
            run_id=run_id,
            query_id=query_id,
            system=system,
            query_type=query_type,
            correct=correct,
        correct_official=correct_official,
            recall_at_5=metrics.recall_at_k,
            precision_at_5=metrics.precision_at_k,
            mrr=metrics.mrr,
            multi_source=metrics.multi_source_coverage,
            citation_precision=None,
            citations_made=0,
            abstained=1,
            is_null=int(is_null),
            answer=NULL_PHRASE,
            status="insufficient",
            gold_documents=gold_docs,
            retrieved_documents=[],
            latency_ms=latency_ms,
            cost_usd=0.0,
            context_hash=answer_context_hash(""),
        )

    if isinstance(retriever, OracleDiagnosticRetriever):
        candidates = retriever.retrieve_for_gold(query, gold_docs)
    else:
        candidates = await retriever.retrieve(request)

    if isinstance(retriever, ProductRetriever):
        packed = await pack_product(
            retriever,
            query,
            candidates,
            budget_tokens=cfg.get("context_budget_tokens", 4000),
            include_header=cfg.get("passage_header", True),
            origin_by_document=origin_map,
            max_documents=cfg.get("pack_k", 5),
        )
    else:
        packed = pack_candidates(
            candidates,
            budget_tokens=cfg.get("context_budget_tokens", 4000),
            include_header=cfg.get("passage_header", True),
            origin_by_document=origin_map,
            max_documents=cfg.get("pack_k", 5),
        )
    active_retry = retry_cfg or RetryConfig()
    answer, call_stats, err = await _answer_with_retry(
        answerer,
        query,
        packed,
        system=system,
        retry_cfg=active_retry,
    )
    if api_usage is not None:
        api_usage.merge(call_stats)
    latency_ms = (time.perf_counter() - started) * 1000.0

    unique_packed_docs = list(dict.fromkeys(packed.document_ids))
    metrics = evidence_metrics(unique_packed_docs, gold_docs, k=5)

    if answer is None:
        err_msg = f"{type(err).__name__}: {err}" if err is not None else "Unknown LLM failure"
        return QueryResult(
            run_id=run_id,
            query_id=query_id,
            system=system,
            query_type=query_type,
            correct=0,
            recall_at_5=metrics.recall_at_k,
            precision_at_5=metrics.precision_at_k,
            mrr=metrics.mrr,
            multi_source=metrics.multi_source_coverage,
            citation_precision=None,
            citations_made=0,
            abstained=0,
            is_null=int(is_null),
            answer="",
            status="error",
            gold_documents=gold_docs,
            retrieved_documents=unique_packed_docs,
            latency_ms=latency_ms,
            cost_usd=0.0,
            context_hash=answer_context_hash(packed.context_text),
            failed=1,
            error=err_msg,
            cached=0,
            attempts=call_stats.api_attempts,
            api_attempts=call_stats.api_attempts,
            api_successes=call_stats.api_successes,
            api_failures=call_stats.api_failures,
            api_cost_usd=0.0,
        )

    report = gate.evaluate(query, packed)

    status = answer.status
    if report.insufficient and status == "supported":
        status = "insufficient"

    passages_by_doc: dict[str, list[str]] = {}
    for p in packed.passages:
        passages_by_doc.setdefault(p.document_id, []).append(p.text)
    verified = verify_claims(
        answer.claims,
        passages_by_doc=passages_by_doc,
        known_document_ids=known_document_ids,
        prior_status=status,
    )
    citations_made = len(answer.claims)
    citation_precision = (
        len(verified.ok_claims) / citations_made if citations_made > 0 else None
    )

    abstained = status == "insufficient"
    pred = NULL_PHRASE if (abstained or not answer.answer) else answer.answer
    correct = int(answer_correct(pred, gold_answer) if gold_answer is not None else False)
    correct_official = int(official_correct(pred, gold_answer) if gold_answer is not None else False)

    total_attempts = max(1, call_stats.api_attempts if call_stats.api_attempts > 0 else 1)
    return QueryResult(
        run_id=run_id,
        query_id=query_id,
        system=system,
        query_type=query_type,
        correct=correct,
        correct_official=correct_official,
        recall_at_5=metrics.recall_at_k,
        precision_at_5=metrics.precision_at_k,
        mrr=metrics.mrr,
        multi_source=metrics.multi_source_coverage,
        citation_precision=citation_precision,
        citations_made=citations_made,
        abstained=int(abstained),
        is_null=int(is_null),
        answer=answer.answer,
        status=status,
        gold_documents=gold_docs,
        retrieved_documents=unique_packed_docs,
        latency_ms=latency_ms,
        cost_usd=answer.cost_usd,
        context_hash=answer_context_hash(packed.context_text),
        failed=0,
        error=None,
        cached=int(bool(call_stats.cache_hits)),
        attempts=total_attempts,
        api_attempts=call_stats.api_attempts,
        api_successes=call_stats.api_successes,
        api_failures=call_stats.api_failures,
        api_cost_usd=call_stats.api_cost_usd,
    )


def answer_context_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _clean(values: list[Any]) -> list[float]:
    out: list[float] = []
    for v in values:
        if v is None:
            continue
        f = float(v)
        if not math.isnan(f):
            out.append(f)
    return out


def _mean_ci(values: list[Any]) -> tuple[float, float, float]:
    cleaned = _clean(values)
    if not cleaned:
        return (float("nan"), float("nan"), float("nan"))
    lo, hi = bootstrap_ci(cleaned)
    return (sum(cleaned) / len(cleaned), lo, hi)


def _agg(rows: list[QueryResult]) -> dict[str, Any]:
    non_null = [r for r in rows if not r.is_null]
    null_rows = [r for r in rows if r.is_null]
    latencies = [r.latency_ms for r in rows]
    tp = sum(1 for r in rows if r.abstained and r.is_null)
    fp = sum(1 for r in rows if r.abstained and not r.is_null)
    citing = [r.citation_precision for r in rows if r.citation_precision is not None]
    return {
        "n": len(rows),
        "accuracy": _mean_ci([r.correct for r in rows]),
        "accuracy_official": _mean_ci([r.correct_official for r in rows]),
        "recall_at_5": _mean_ci([r.recall_at_5 for r in non_null]),
        "precision_at_5": _mean_ci([r.precision_at_5 for r in non_null]),
        "mrr": _mean_ci([r.mrr for r in non_null]),
        "multi_source": _mean_ci([r.multi_source for r in rows if r.multi_source is not None]),
        "citation_precision": _mean_ci(citing),
        "citations_made": sum(r.citations_made for r in rows),
        "abstention_rate": (sum(r.abstained for r in rows) / len(rows)) if rows else float("nan"),
        "null_recall": (tp / len(null_rows)) if null_rows else float("nan"),
        "null_precision": (tp / (tp + fp)) if (tp + fp) else float("nan"),
        "latency_p50": statistics.median(latencies) if latencies else float("nan"),
        "latency_p95": float(np.percentile(latencies, 95)) if latencies else float("nan"),
        "cost_mean": (sum(r.cost_usd for r in rows) / len(rows)) if rows else float("nan"),
        "failed_count": sum(r.failed for r in rows),
        "cache_hits": sum(r.cached for r in rows),
        "api_attempts": sum(r.api_attempts for r in rows),
        "api_successes": sum(r.api_successes for r in rows),
        "api_failures": sum(r.api_failures for r in rows),
        "api_cost_usd": sum(r.api_cost_usd for r in rows),
    }


def _macro_overall(system: str, by_type: dict[str, dict[str, dict]], pooled: dict[str, Any]) -> dict[str, Any]:
    out = dict(pooled)
    for key, _ in METRIC_COLUMNS:
        if key in {"multi_source", "citation_precision"}:
            continue
        means = [by_type[t][system][key][0] for t in by_type if system in by_type[t]]
        means = [m for m in means if not math.isnan(m)]
        if means:
            out[key] = (sum(means) / len(means), pooled[key][1], pooled[key][2])
    return out


async def run(
    config_path: str = "eval.yaml",
    *,
    split: str = "dev",
    systems: list[str] | None = None,
    limit: int | None = None,
    output_dir: str | None = None,
    reindex: bool = False,
    allow_stub: bool = False,
    answer_mode_override: str | None = None,
    embedder_override: str | None = None,
    extraction_override: str | None = None,
    kuzu_path_override: str | None = None,
    source_map_override: str | None = None,
    include_diagnostics: bool = True,
    purpose: str | None = None,
    rerun_reason: str | None = None,
    ledger_path: str | Path | None = DEFAULT_LEDGER_PATH,
    repo_root: str | Path = ".",
    retry_config: RetryConfig | None = None,
    concurrency: int = 1,
) -> dict[str, Any]:
    load_env()
    cfg = load_config(config_path)
    paths = cfg.get("paths", {})
    systems = systems or cfg.get("systems", DEFAULT_SYSTEMS)
    modes = resolve_modes(
        cfg,
        answer_mode=answer_mode_override,
        embedder=embedder_override,
        extraction=extraction_override,
    )
    enforce_stub_policy(modes, allow_stub=allow_stub)
    cfg_hash = config_hash(config_path)

    store = EvidenceStore(paths["sqlite"])
    if split == "test":
        verify_test_split_gate(
            modes=modes,
            allow_stub=allow_stub,
            config_hash=cfg_hash,
            store=store,
            rerun_reason=rerun_reason,
            repo_root=repo_root,
        )

    if modes.uses_stub:
        print(
            "NOT RESULTS: running with non-default stub/hashing/regex components: "
            + "; ".join(modes.non_default_reasons),
            file=sys.stderr,
        )

    corpus = load_corpus(paths["multihop_corpus"])
    questions = load_qa(paths["multihop_qa"])
    by_url = corpus_by_url(corpus)

    splits_path = cfg.get("splits", {}).get("path", "eval/data/splits.json")
    if not Path(splits_path).exists():
        splits = build_splits(
            questions,
            seed=cfg.get("seed", 42),
            dev_per_type=cfg.get("splits", {}).get("dev_per_type", 25),
            test_per_type=cfg.get("splits", {}).get("test_per_type", 100),
        )
        write_splits(splits_path, splits)
    else:
        splits = load_splits(splits_path)
    selected = select_split(questions, splits, split, limit=limit)

    if reindex or not store.iter_passage_rows():
        register_corpus(
            store,
            corpus,
            chunk_size=cfg.get("chunk_size", 512),
            overlap=cfg.get("chunk_overlap", 64),
        )
    records = load_records(store, corpus="bench")
    known_document_ids = {r.document_id for r in records}
    origin_map = store.origin_by_document(corpus="bench")

    cache = DiskCache(paths.get("llm_cache", "data/cache/llm"))
    answerer = Answerer(
        cache,
        model=cfg.get("answer", {}).get("model", "gpt-4o-mini"),
        prompt_version=cfg.get("answer", {}).get("prompt_version", "answer-v1"),
        mode=modes.answer_mode,
    )
    embedder = (
        make_embedder(cache, embedder=modes.embedder)
        if ({"B", "C", "E", "F"} & set(systems))
        else None
    )
    gate = AnswerabilityGate(
        enabled=cfg.get("answerability_enabled", True),
        max_missing=cfg.get("answerability_max_missing", 2),
    )

    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{split}"
    gateway: GraphGateway | None = None
    source_map: dict[str, str] | None = None
    source_map_file: Path | None = None
    source_check: dict[str, list[str]] | None = None
    if GRAPH_SYSTEMS & set(systems):
        gateway = GraphGateway.from_eval_yaml(
            config_path,
            extraction_override=modes.extraction,
            kuzu_path_override=kuzu_path_override,
        )
        await gateway.__aenter__()
        source_map_file = Path(source_map_override) if source_map_override else source_map_path(cfg)
        if not source_map_file.exists():
            raise RuntimeError(f"graph systems need {source_map_file}; run `make build-graph` first")
        source_map = json.loads(source_map_file.read_text())
        # Phase 0 safety: abort loudly if the graph lacks these sources (wrong backend).
        source_check = await gateway.verify_sources(source_map)

    try:
        retrievers = build_retrievers(
            systems,
            records=records,
            embedder=embedder,
            cfg=cfg,
            gateway=gateway,
            source_map=source_map,
        )
        oracle = OracleDiagnosticRetriever(records, by_url) if include_diagnostics else None
        diag_names = [DIAGNOSTIC_ABSTAIN, DIAGNOSTIC_ORACLE] if include_diagnostics else []
        rows: list[QueryResult] = []
        diag_rows: list[QueryResult] = []
        api_usage = AnswerCallStats()
        active_retry = retry_config or RetryConfig()
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _one_question(query_id: str, question: dict[str, Any]) -> tuple[list[QueryResult], list[QueryResult]]:
            # Systems for one question stay sequential (so F/G reuse D's cached traversal);
            # questions run concurrently up to `concurrency`.
            async with sem:
                q_rows: list[QueryResult] = []
                q_diag: list[QueryResult] = []
                for system in systems:
                    q_rows.append(
                        await _run_one(
                            run_id=run_id,
                            query_id=query_id,
                            question=question,
                            system=system,
                            retriever=retrievers[system],
                            answerer=answerer,
                            gate=gate,
                            cfg=cfg,
                            by_url=by_url,
                            known_document_ids=known_document_ids,
                            origin_map=origin_map,
                            retry_cfg=active_retry,
                            api_usage=api_usage,
                        )
                    )
                for dname in diag_names:
                    q_diag.append(
                        await _run_one(
                            run_id=run_id,
                            query_id=query_id,
                            question=question,
                            system=dname,
                            retriever=oracle if dname == DIAGNOSTIC_ORACLE else None,
                            answerer=answerer,
                            gate=gate,
                            cfg=cfg,
                            by_url=by_url,
                            known_document_ids=known_document_ids,
                            origin_map=origin_map,
                            retry_cfg=active_retry,
                            api_usage=api_usage,
                        )
                    )
                return q_rows, q_diag

        # gather preserves input order, so rows stay in question order.
        for q_rows, q_diag in await asyncio.gather(*(_one_question(q, qq) for q, qq in selected)):
            rows.extend(q_rows)
            diag_rows.extend(q_diag)
    finally:
        if gateway is not None:
            await gateway.__aexit__(None, None, None)

    by_type: dict[str, dict[str, dict]] = {}
    for qtype in sorted({r.query_type for r in rows}):
        by_type[qtype] = {
            system: _agg([r for r in rows if r.system == system and r.query_type == qtype])
            for system in systems
        }
    overall = {
        system: _macro_overall(system, by_type, _agg([r for r in rows if r.system == system]))
        for system in systems
    }

    correct_by_system: dict[str, dict[str, float]] = {system: {} for system in systems}
    for r in rows:
        correct_by_system[r.system][r.query_id] = float(r.correct)
    comparisons = build_comparisons(correct_by_system, [qid for qid, _ in selected])

    diag_by_type: dict[str, dict[str, dict]] = {}
    diag_overall: dict[str, dict] = {}
    if diag_rows:
        for qtype in sorted({r.query_type for r in diag_rows}):
            diag_by_type[qtype] = {
                dname: _agg([r for r in diag_rows if r.system == dname and r.query_type == qtype])
                for dname in diag_names
            }
        diag_overall = {
            dname: _macro_overall(dname, diag_by_type, _agg([r for r in diag_rows if r.system == dname]))
            for dname in diag_names
        }

    embedder_name = getattr(embedder, "name", modes.embedder)
    mode = modes.answer_mode
    extraction = modes.extraction
    # Rule 5: any run using a stub answerer / hashing embedder / regex extraction
    # must say so in its header, and its numbers must not be called results.
    non_default = list(modes.non_default_reasons)
    # Report how the graph was actually BUILT, not what the config currently says:
    # a graph built with regex extraction must never be labelled "llm".
    graph_build: dict[str, Any] | None = None
    if gateway is not None and source_map_file is not None:
        graph_build = read_graph_build_meta(source_map_file)
        built_with = (graph_build or {}).get("extraction")
        if built_with is None:
            extraction = "unverified (no graph build metadata)"
            non_default.append("graph build provenance unknown (no *_meta.json next to source map)")
        elif built_with != modes.extraction:
            extraction = str(built_with)
            non_default.append(
                f"graph was built with extraction={built_with!r} (config says {modes.extraction!r})"
            )
        if graph_build and graph_build.get("backend") not in (None, gateway.backend):
            non_default.append(
                f"graph built on backend={graph_build.get('backend')!r} but read via {gateway.backend!r}"
            )
    gstate = git_state(repo_root)

    all_rows = rows + diag_rows
    failures = [
        {
            "query_id": r.query_id,
            "system": r.system,
            "attempts": r.attempts,
            "error": r.error,
        }
        for r in all_rows
        if r.failed
    ]
    failed_count = len(failures)
    run_status = "incomplete" if failed_count > 0 else "completed"

    run_record = {
        "run_id": run_id,
        "run_status": run_status,
        "incomplete": bool(failed_count > 0),
        "split": split,
        "systems": systems,
        "diagnostics": diag_names,
        "pack_k": cfg.get("pack_k", 5),
        "n_questions": len(selected),
        "backend": gateway.backend if gateway is not None else None,
        "graph": gateway.graph_description if gateway is not None else None,
        "source_map": str(source_map_file) if source_map_file is not None else None,
        "source_map_hash": file_hash(source_map_file) if source_map_file is not None else None,
        "extraction": extraction,
        "graph_build": graph_build,
        "answer_mode": mode,
        "embedder": embedder_name,
        "model": answerer.model if mode == "llm" else "stub",
        "config_hash": cfg_hash,
        "git_sha": gstate.sha,
        "git_dirty": gstate.dirty,
        "purpose": purpose or split,
        "rerun_reason": rerun_reason,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source_check": {
            "expected": len(source_map) if source_map else 0,
            "missing": len(source_check["missing"]) if source_check else 0,
            "extra": len(source_check["extra"]) if source_check else 0,
        },
        "non_default": non_default,
        "failed_count": failed_count,
        "failures": failures,
        "api_usage": {
            "api_attempts": api_usage.api_attempts,
            "api_successes": api_usage.api_successes,
            "api_failures": api_usage.api_failures,
            "cache_hits": api_usage.cache_hits,
            "api_cost_usd": round(api_usage.api_cost_usd, 8),
            "total_cost_usd": round(sum(r.cost_usd for r in all_rows), 8),
        },
    }
    meta = dict(run_record)
    data = {
        "meta": meta,
        "overall": overall,
        "by_type": by_type,
        "comparisons": comparisons,
        "diagnostics": {"overall": diag_overall, "by_type": diag_by_type},
    }

    out_root = Path(output_dir or paths.get("results", "results"))
    run_dir = out_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run_record.json").write_text(json.dumps(run_record, indent=2) + "\n")
    with (run_dir / "results.jsonl").open("w") as handle:
        for row in all_rows:
            handle.write(json.dumps(asdict(row)) + "\n")
    (run_dir / "report.md").write_text(render_report(data))
    _persist_sqlite(store, meta, all_rows)
    store.close()
    if ledger_path is not None:
        append_ledger_entry(meta, overall, ledger_path=ledger_path, purpose=purpose or split)
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "meta": meta,
        "overall": overall,
        "diagnostics": {"overall": diag_overall, "by_type": diag_by_type},
    }


def _persist_sqlite(store: EvidenceStore, meta: dict[str, Any], rows: list[QueryResult]) -> None:
    failed_count = int(meta.get("failed_count") or 0)
    run_status = str(meta.get("run_status") or ("incomplete" if failed_count > 0 else "completed"))
    store.execute(
        "INSERT OR REPLACE INTO eval_runs"
        "(run_id, git_sha, config_hash, split, started_at, status, failed_count)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            meta["run_id"],
            meta["git_sha"],
            meta["config_hash"],
            meta["split"],
            meta["created_at"],
            run_status,
            failed_count,
        ),
    )
    for row in rows:
        db_answer = f"[ERROR] {row.error}" if row.failed else row.answer
        store.execute(
            "INSERT OR REPLACE INTO eval_results"
            "(run_id, query_id, system, retrieved_json, context_hash, answer, correct, latency_ms, cost_usd,"
            " status, failed, error, attempts, cached)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row.run_id,
                row.query_id,
                row.system,
                json.dumps(row.retrieved_documents),
                row.context_hash,
                db_answer,
                row.correct,
                row.latency_ms,
                row.cost_usd,
                row.status,
                row.failed,
                row.error,
                row.attempts,
                row.cached,
            ),
        )
    store.commit()


def main(argv: list[str] | None = None) -> None:
    import litellm

    # A hung provider read must fail in minutes, not litellm's 600 s default; the
    # retry policy (408/429/5xx) then retries it instead of stalling the run.
    litellm.request_timeout = 120
    parser = argparse.ArgumentParser(prog="casegraph.evaluation.runner")
    parser.add_argument("--config", default="eval.yaml")
    parser.add_argument("--split", default="dev", choices=["dev", "test", "fast"])
    parser.add_argument("--systems", default=None, help="comma-separated, e.g. A,B,C,E")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--concurrency", type=int, default=1, help="questions answered in parallel")
    parser.add_argument("--output", default=None)
    parser.add_argument("--reindex", action="store_true")
    parser.add_argument("--allow-stub", action="store_true")
    parser.add_argument("--answer-mode", choices=["llm", "stub"], default=None)
    parser.add_argument("--embedder", default=None)
    parser.add_argument("--extraction", choices=["llm", "regex"], default=None)
    parser.add_argument("--kuzu-path", default=None)
    parser.add_argument("--source-map", default=None)
    parser.add_argument("--no-diagnostics", action="store_true")
    parser.add_argument("--purpose", default=None)
    parser.add_argument("--rerun-reason", default=None)
    args = parser.parse_args(argv)

    systems = args.systems.split(",") if args.systems else None
    result = asyncio.run(
        run(
            args.config,
            split=args.split,
            systems=systems,
            limit=args.limit,
            output_dir=args.output,
            reindex=args.reindex,
            allow_stub=args.allow_stub,
            answer_mode_override=args.answer_mode,
            embedder_override=args.embedder,
            concurrency=args.concurrency,
            extraction_override=args.extraction,
            kuzu_path_override=args.kuzu_path,
            source_map_override=args.source_map,
            include_diagnostics=not args.no_diagnostics,
            purpose=args.purpose,
            rerun_reason=args.rerun_reason,
        )
    )
    usage = result["meta"].get("api_usage") or {}
    print(
        f"run {result['run_id']} ({result['meta'].get('run_status', 'completed')}) -> {result['run_dir']} | "
        f"api_attempts={usage.get('api_attempts', 0)} api_successes={usage.get('api_successes', 0)} "
        f"api_failures={usage.get('api_failures', 0)} cache_hits={usage.get('cache_hits', 0)} "
        f"failed_questions={result['meta'].get('failed_count', 0)} "
        f"api_cost=${float(usage.get('api_cost_usd', 0.0)):.5f}"
    )


if __name__ == "__main__":
    main()
