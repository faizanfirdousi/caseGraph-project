"""Failure funnel and reachability ceiling (§8.6).

A losing system is only explicable if every graded answer is attributed to a
stage of the pipeline. This module classes each answer into exactly one bucket:

``correct``            the answer matched gold
``null_correct``       a null question answered with the abstention phrase
``null_wrong``         a null question answered with something else
``no_gold``            a non-null question with no resolvable gold documents
``extraction_miss``    a gold document is absent from the ingested corpus
``not_reached``        no gold document appears in the retriever's candidates
``dropped_by_packer``  a gold document was retrieved but the packer dropped it
``in_context_wrong``   a gold document reached the context but the answer is wrong

``classify_answer`` is a pure function of the graded row and the document sets,
so it is unit-tested without a graph, corpus or model. ``main`` wires it to a
real run: the run JSONL records only the *packed* documents, so the CLI replays
retrieval from the config to recover the pre-pack candidates, then joins them
with the run's recorded correctness.

Reachability ceiling: for each system, the share of non-null questions whose
gold documents are *all* present in the retrieved candidates. This is the upper
bound that retrieval could ever reach given the seeds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLASSES = (
    "correct",
    "null_correct",
    "null_wrong",
    "no_gold",
    "extraction_miss",
    "not_reached",
    "dropped_by_packer",
    "in_context_wrong",
)


def classify_answer(
    *,
    is_null: bool,
    correct: bool,
    gold_docs: list[str],
    candidate_docs: list[str],
    packed_docs: list[str],
    corpus_docs: set[str] | list[str],
) -> str:
    """Attribute one graded answer to a single funnel bucket (pure)."""
    gold = set(gold_docs)
    if not gold:
        if is_null:
            return "null_correct" if correct else "null_wrong"
        return "no_gold"
    if not gold <= set(corpus_docs):
        return "extraction_miss"
    if correct:
        return "correct"
    if not (gold & set(candidate_docs)):
        return "not_reached"
    if not (gold & set(packed_docs)):
        return "dropped_by_packer"
    return "in_context_wrong"


@dataclass
class FunnelRow:
    system: str
    query_type: str
    is_null: bool
    correct: bool
    gold_docs: list[str]
    candidate_docs: list[str]
    packed_docs: list[str]


@dataclass
class FunnelSummary:
    overall: dict[str, dict[str, int]] = field(default_factory=dict)
    by_type: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    reachability: dict[str, dict[str, float]] = field(default_factory=dict)
    corpus_documents: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "classes": list(CLASSES),
            "corpus_documents": self.corpus_documents,
            "overall": self.overall,
            "by_type": self.by_type,
            "reachability": self.reachability,
        }


def _empty_bucket() -> dict[str, int]:
    return {"n": 0, **{c: 0 for c in CLASSES}}


def summarize(rows: list[FunnelRow], corpus_docs: set[str]) -> FunnelSummary:
    """Count each bucket per system (overall and per query type) and ceilings."""
    summary = FunnelSummary(corpus_documents=len(corpus_docs))
    reach: dict[str, dict[str, int]] = defaultdict(lambda: {"n": 0, "full": 0, "any": 0})
    for row in rows:
        cls = classify_answer(
            is_null=row.is_null,
            correct=row.correct,
            gold_docs=row.gold_docs,
            candidate_docs=row.candidate_docs,
            packed_docs=row.packed_docs,
            corpus_docs=corpus_docs,
        )
        overall = summary.overall.setdefault(row.system, _empty_bucket())
        overall["n"] += 1
        overall[cls] += 1
        typed = summary.by_type.setdefault(row.query_type, {}).setdefault(row.system, _empty_bucket())
        typed["n"] += 1
        typed[cls] += 1

        if not row.is_null and row.gold_docs:
            gold = set(row.gold_docs)
            cand = set(row.candidate_docs)
            reach[row.system]["n"] += 1
            if gold <= cand:
                reach[row.system]["full"] += 1
            if gold & cand:
                reach[row.system]["any"] += 1

    for system, counts in reach.items():
        n = counts["n"]
        summary.reachability[system] = {
            "n": n,
            "ceiling_full": (counts["full"] / n) if n else float("nan"),
            "ceiling_any": (counts["any"] / n) if n else float("nan"),
        }
    return summary


def render_funnel(summary: FunnelSummary) -> str:
    """Markdown table: one row per system, one column per bucket."""
    lines: list[str] = []
    lines.append("# Failure funnel")
    lines.append("")
    lines.append(
        f"Buckets are mutually exclusive and cover every graded answer. "
        f"Corpus documents: {summary.corpus_documents}."
    )
    lines.append("")
    header = "| System | n | " + " | ".join(CLASSES) + " |"
    sep = "| --- | --- | " + " | ".join("---" for _ in CLASSES) + " |"
    lines.append(header)
    lines.append(sep)
    for system in sorted(summary.overall):
        b = summary.overall[system]
        cells = [str(b["n"])] + [str(b[c]) for c in CLASSES]
        lines.append(f"| {system} | " + " | ".join(cells) + " |")
    lines.append("")

    if summary.reachability:
        lines.append("## Reachability ceiling (non-null questions)")
        lines.append("")
        lines.append(
            "`full` = every gold document was retrieved; `any` = at least one was. "
            "This is the retrieval upper bound, independent of the answerer."
        )
        lines.append("")
        lines.append("| System | n | ceiling (full) | ceiling (any) |")
        lines.append("| --- | --- | --- | --- |")
        for system in sorted(summary.reachability):
            r = summary.reachability[system]
            lines.append(
                f"| {system} | {r['n']} | {_pct(r['ceiling_full'])} | {_pct(r['ceiling_any'])} |"
            )
        lines.append("")

    for qtype in sorted(summary.by_type):
        lines.append(f"## Type: `{qtype}`")
        lines.append("")
        lines.append(header)
        lines.append(sep)
        for system in sorted(summary.by_type[qtype]):
            b = summary.by_type[qtype][system]
            cells = [str(b["n"])] + [str(b[c]) for c in CLASSES]
            lines.append(f"| {system} | " + " | ".join(cells) + " |")
        lines.append("")
    return "\n".join(lines) + "\n"


def _pct(value: float) -> str:
    if math.isnan(value):
        return "—"
    return f"{value * 100:.1f}%"


def load_run_rows(run_dir: str | Path, systems: list[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """Read results.jsonl -> {(query_id, system): row} for the ranked systems."""
    path = Path(run_dir) / "results.jsonl"
    wanted = set(systems)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if row.get("system") not in wanted:
            continue
        out[(str(row["query_id"]), str(row["system"]))] = row
    return out


def _doc_ids(candidates: list[Any]) -> list[str]:
    return list(dict.fromkeys(c.document_id for c in candidates))


async def collect_rows(
    *,
    cfg: dict[str, Any],
    config_path: str | Path,
    split: str,
    systems: list[str],
    limit: int | None,
    embedder_name: str,
    run_rows: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> tuple[list[FunnelRow], set[str]]:
    """Replay retrieval for every (question, system) to recover candidates."""
    from casegraph.evaluation.multihop import (
        corpus_by_url,
        gold_document_ids,
        is_null_question,
        load_corpus,
        load_qa,
    )
    from casegraph.evaluation.runner import build_retrievers
    from casegraph.evaluation.splits import load_splits, select_split
    from casegraph.graph.build import source_map_path
    from casegraph.graph.gateway import GraphGateway
    from casegraph.retrieval.protocol import RetrievalRequest, load_records
    from casegraph.retrieval.vector import make_embedder
    from casegraph.storage.cache import DiskCache
    from casegraph.storage.sqlite import EvidenceStore

    paths = cfg["paths"]
    corpus = load_corpus(paths["multihop_corpus"])
    by_url = corpus_by_url(corpus)
    corpus_docs = {d.document_id for d in corpus}
    questions = load_qa(paths["multihop_qa"])
    splits = load_splits(cfg["splits"]["path"])
    selected = select_split(questions, splits, split, limit=limit)

    store = EvidenceStore(paths["sqlite"])
    try:
        records = load_records(store, corpus="bench")
    finally:
        store.close()

    graph_systems = {"D", "F"} & set(systems)
    needs_vector = {"B", "C", "E", "F"} & set(systems)
    cache = DiskCache(paths.get("llm_cache", "data/cache/llm"))
    embedder = make_embedder(cache, embedder=embedder_name) if needs_vector else None
    source_map = (
        json.loads(source_map_path(cfg).read_text()) if graph_systems else None
    )
    gateway = None
    if graph_systems:
        gateway = GraphGateway.from_eval_yaml(config_path)
        await gateway.__aenter__()
    try:
        retrievers = build_retrievers(
            systems,
            records=records,
            embedder=embedder,
            cfg=cfg,
            gateway=gateway,
            source_map=source_map,
        )
        rows: list[FunnelRow] = []
        for query_id, question in selected:
            for system in systems:
                request = RetrievalRequest(
                    query=question["query"], query_id=query_id, top_k=cfg.get("top_k", 20)
                )
                candidates = await retrievers[system].retrieve(request)
                run_row = (run_rows or {}).get((str(query_id), system), {})
                rows.append(
                    FunnelRow(
                        system=system,
                        query_type=question.get("question_type", "unknown"),
                        is_null=is_null_question(question),
                        correct=bool(run_row.get("correct", 0)),
                        gold_docs=gold_document_ids(question, by_url),
                        candidate_docs=_doc_ids(candidates),
                        packed_docs=list(run_row.get("retrieved_documents") or []),
                    )
                )
    finally:
        if gateway is not None:
            await gateway.__aexit__(None, None, None)
    return rows, corpus_docs


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="casegraph.evaluation.funnel")
    parser.add_argument("--config", default="benchmark/configs/eval.yaml")
    parser.add_argument("--split", default="dev", choices=["dev", "test", "fast"])
    parser.add_argument("--systems", default=None, help="comma-separated; default: config systems")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--run-dir", default=None, help="results/<run_id> to join correctness/packed docs")
    parser.add_argument("--embedder", default=None, help="override embedder (default: config, else 'hashing')")
    parser.add_argument("--output", default=None, help="write funnel.md here (default: <run-dir>/funnel.md)")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    from casegraph.config import load_env
    from casegraph.evaluation.runner import load_config

    load_env()
    cfg = load_config(args.config)
    systems = args.systems.split(",") if args.systems else list(cfg.get("systems", []))
    embedder_name = (
        args.embedder or cfg.get("embedder") or (cfg.get("embedding") or {}).get("model") or "hashing"
    )
    run_rows = load_run_rows(args.run_dir, systems) if args.run_dir else None

    rows, corpus_docs = asyncio.run(
        collect_rows(
            cfg=cfg,
            config_path=args.config,
            split=args.split,
            systems=systems,
            limit=args.limit,
            embedder_name=embedder_name,
            run_rows=run_rows,
        )
    )
    summary = summarize(rows, corpus_docs)
    report = render_funnel(summary)

    out_path = Path(args.output) if args.output else (
        Path(args.run_dir) / "funnel.md" if args.run_dir else Path("funnel.md")
    )
    out_path.write_text(report)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summary.to_dict(), indent=2) + "\n")
    print(report)
    print(f"wrote {out_path}")


if __name__ == "__main__":
    main()
