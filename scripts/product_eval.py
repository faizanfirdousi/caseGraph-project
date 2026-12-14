#!/usr/bin/env python
"""Opt-in product head-to-head eval: product Ask vs an "all docs in one prompt" baseline.

Each golden question is answered twice on the same model:
  1. "product"  — the real Ask pipeline (retrieval + packer + answerer + verifier).
  2. "baseline" — a single prompt containing every incident document, then the
     same deterministic verifier applied to that model's claims.

Writes a per-question CSV of verified quotes, wrong abstains, conflicts surfaced,
cost, and latency. No article text is written to the CSV or committed to the repo.
Requires a live LLM key. Run with `make product-eval`.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import time
from pathlib import Path
from typing import Any

from casegraph.api.main import bootstrap_workspace
from casegraph.config import (
    MissingCredentialsError,
    load_env,
    require_api_key,
    resolve_default_model,
)
from casegraph.ingestion.extract import _strip_json_fences
from casegraph.ingestion.fictional_seed import fictional_seed_extractions
from casegraph.reasoning.answer import Answerer
from casegraph.reasoning.incident_ask import (
    INCIDENT_ASK_PROMPT,
    ask_incident,
    load_incident_records,
)
from casegraph.reasoning.verify import CitedClaim, verify_claims
from casegraph.storage.cache import DiskCache
from casegraph.workspaces.costs import compute_cost_usd, estimate_tokens

DEFAULT_GOLDEN = Path("tests/golden_product/head_to_head.json")
DEFAULT_OUT = Path("results/product_eval/head_to_head.csv")
DEFAULT_WORKSPACE = Path("results/product_eval/workspace")


class _SeedOnlyLLM:
    """Offline stand-in so ingestion/adjudication never spends LLM calls during eval setup."""

    model = "seed-only"

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        return {
            "verdict": "differs",
            "explanation": "seed-only mode: conflict recorded without an LLM.",
        }


def load_questions(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return list(data.get("questions", []))


def _conflicts_surfaced(answer_text: str, terms: list[str] | None) -> int | None:
    if not terms:
        return None
    lowered = (answer_text or "").lower()
    hits = sum(1 for term in terms if term.lower() in lowered)
    return 1 if hits >= 2 else 0


async def _run_product(state: Any, question: str) -> dict[str, Any]:
    usage = {"cost": 0.0}

    def _on_usage(
        purpose: str,
        version_id: str | None,
        model_name: str,
        in_tok: int,
        out_tok: int,
        res_tok: Any,
        reported_cost: float | None,
    ) -> None:
        cost = reported_cost if reported_cost is not None else compute_cost_usd(model_name, in_tok, out_tok)
        usage["cost"] += float(cost or 0.0)

    start = time.perf_counter()
    result = await ask_incident(
        store=state.store,
        gateway=state.gateway,
        answerer=state.answerer,
        question=question,
        on_llm_usage=_on_usage,
    )
    return {
        "status": result["status"],
        "answer": result["answer"],
        "verified_quotes": len(result["claims"]),
        "cost_usd": usage["cost"],
        "latency_s": time.perf_counter() - start,
    }


def _run_baseline(
    model: str,
    question: str,
    records: list[Any],
    passages_by_doc: dict[str, list[str]],
    known_ids: set[str],
) -> dict[str, Any]:
    import litellm

    context = "\n\n".join(f"[{r.document_id}] {r.text}" for r in records)
    extra = {"drop_params": True} if model.startswith("gemini/") else {}
    start = time.perf_counter()
    resp = litellm.completion(
        model=model,
        messages=[
            {"role": "system", "content": INCIDENT_ASK_PROMPT},
            {"role": "user", "content": f"{context}\n\nQuestion: {question}"},
        ],
        temperature=0,
        max_tokens=2048,
        response_format={"type": "json_object"},
        **extra,
    )
    latency = time.perf_counter() - start
    content = _strip_json_fences(resp.choices[0].message.content or "")
    cost = float(getattr(resp, "_hidden_params", {}).get("response_cost", 0.0) or 0.0)
    if cost <= 0.0:
        in_tok = estimate_tokens(INCIDENT_ASK_PROMPT + context + question)
        cost = float(compute_cost_usd(model, in_tok, estimate_tokens(content)) or 0.0)
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        data = {}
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
    verified = verify_claims(
        claims,
        passages_by_doc=passages_by_doc,
        known_document_ids=known_ids,
        prior_status=str(data.get("status", "insufficient")),
    )
    return {
        "status": verified.status,
        "answer": str(data.get("answer", "")),
        "verified_quotes": len(verified.ok_claims),
        "cost_usd": cost,
        "latency_s": latency,
    }


async def _run(args: argparse.Namespace) -> int:
    load_env()
    model = args.model or resolve_default_model()
    require_api_key(f"product-eval (model={model})", model=model)

    ws_dir = Path(args.workspace_dir)
    ws_dir.mkdir(parents=True, exist_ok=True)
    answerer = Answerer(DiskCache(ws_dir / "llm_cache"), model=model, mode="llm")
    state = await bootstrap_workspace(
        workspace_dir=ws_dir,
        answerer_override=answerer,
        llm_override=_SeedOnlyLLM(),
        seed_extractions_override=fictional_seed_extractions(),
    )
    try:
        questions = load_questions(args.golden)
        if args.limit:
            questions = questions[: args.limit]

        records = load_incident_records(state.store)
        passages_by_doc: dict[str, list[str]] = {}
        for rec in records:
            passages_by_doc.setdefault(rec.document_id, []).append(rec.text)
        known_ids = {rec.document_id for rec in records}

        rows: list[dict[str, Any]] = []
        for item in questions:
            product = await _run_product(state, item["question"])
            baseline = _run_baseline(model, item["question"], records, passages_by_doc, known_ids)
            for system, result in (("product", product), ("baseline", baseline)):
                wrong_abstain = int(
                    item.get("expect_status", "supported") != "insufficient"
                    and result["status"] == "insufficient"
                )
                conflicts = _conflicts_surfaced(result.get("answer", ""), item.get("conflict_terms"))
                rows.append(
                    {
                        "id": item["id"],
                        "category": item["category"],
                        "system": system,
                        "status": result["status"],
                        "verified_quotes": result["verified_quotes"],
                        "wrong_abstain": wrong_abstain,
                        "conflicts_surfaced": "" if conflicts is None else conflicts,
                        "cost_usd": f"{result['cost_usd']:.6f}",
                        "latency_s": f"{result['latency_s']:.3f}",
                    }
                )

        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        if not rows:
            print("product-eval: no questions to evaluate.")
            return 1
        await asyncio.to_thread(_write_csv, rows, out)

        _print_summary(rows, model, out)
        return 0
    finally:
        await state.gateway.__aexit__(None, None, None)
        state.store.close()


def _write_csv(rows: list[dict[str, Any]], out: Path) -> None:
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _print_summary(rows: list[dict[str, Any]], model: str, out: Path) -> None:
    print(f"product-eval: model={model} rows={len(rows)} -> {out}")
    for system in ("product", "baseline"):
        subset = [r for r in rows if r["system"] == system]
        if not subset:
            continue
        quotes = sum(int(r["verified_quotes"]) for r in subset)
        abstain = sum(int(r["wrong_abstain"]) for r in subset)
        cost = sum(float(r["cost_usd"]) for r in subset)
        latency = sum(float(r["latency_s"]) for r in subset)
        print(
            f"  {system:>8}: questions={len(subset)} verified_quotes={quotes} "
            f"wrong_abstain={abstain} cost=${cost:.4f} latency={latency:.1f}s"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Product vs single-prompt baseline head-to-head eval.")
    parser.add_argument("--golden", default=str(DEFAULT_GOLDEN), help="golden question set (JSON)")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="CSV output path")
    parser.add_argument("--workspace-dir", default=str(DEFAULT_WORKSPACE), help="scratch workspace dir")
    parser.add_argument("--model", default=None, help="override model (default: resolve_default_model())")
    parser.add_argument("--limit", type=int, default=None, help="evaluate only the first N questions")
    args = parser.parse_args()
    try:
        return asyncio.run(_run(args))
    except MissingCredentialsError as exc:
        print(f"product-eval: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
