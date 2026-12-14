"""Append-only evaluation run ledger (G3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

DEFAULT_LEDGER_PATH = Path("benchmark/LEDGER.md")

LEDGER_TABLE_HEADER = (
    "| run_id | started_at | git | config_hash | split | systems | n_q | components | purpose | outcome |\n"
    "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
)


def _escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def format_ledger_row(
    *,
    run_id: str,
    started_at: str,
    git_sha: str | None,
    git_dirty: bool,
    config_hash: str,
    split: str,
    systems: list[str],
    n_questions: int,
    extraction: str,
    answer_mode: str,
    embedder: str,
    backend: str | None,
    purpose: str,
    outcome: str,
) -> str:
    git_cell = (git_sha or "n/a") + ("-dirty" if git_sha and git_dirty else "")
    comp_parts = [f"ext={extraction}", f"ans={answer_mode}", f"emb={embedder}"]
    if backend:
        comp_parts.append(f"db={backend}")
    components = ", ".join(comp_parts)
    cells = [
        run_id,
        started_at,
        git_cell,
        config_hash,
        split,
        ",".join(systems),
        str(n_questions),
        components,
        purpose,
        outcome,
    ]
    return "| " + " | ".join(_escape_cell(c) for c in cells) + " |\n"


def ensure_ledger_file(path: Path = DEFAULT_LEDGER_PATH) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# CaseGraph Evaluation Ledger\n\n"
        "Append-only record of every evaluation run (`src/casegraph/evaluation/runner.py`).\n\n"
        + LEDGER_TABLE_HEADER
    )


def append_ledger_entry(
    meta: dict[str, Any],
    overall: dict[str, Any],
    *,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
    purpose: str = "",
) -> Path:
    path = Path(ledger_path)
    ensure_ledger_file(path)

    systems = list(meta.get("systems") or [])
    acc_parts = []
    for sys_id in systems:
        agg = overall.get(sys_id) or {}
        acc = agg.get("accuracy")
        if isinstance(acc, (list, tuple)) and acc:
            acc_parts.append(f"{sys_id}:{acc[0]:.3f}")
    cost_total = sum(
        float((overall.get(s) or {}).get("cost_mean") or 0.0) * int(meta.get("n_questions") or 0)
        for s in systems
    )
    outcome_bits = []
    if meta.get("incomplete") or int(meta.get("failed_count") or 0) > 0:
        outcome_bits.append(f"INCOMPLETE (failed={int(meta.get('failed_count') or 0)})")
    if meta.get("non_default"):
        outcome_bits.append("NOT RESULTS")
    if acc_parts:
        outcome_bits.append("Acc[" + " ".join(acc_parts) + "]")
    api_usage = meta.get("api_usage")
    if isinstance(api_usage, dict) and "api_cost_usd" in api_usage:
        cost_total = float(api_usage.get("api_cost_usd") or 0.0)
    outcome_bits.append(f"cost=${cost_total:.4f}")
    if meta.get("rerun_reason"):
        outcome_bits.append(f"rerun={meta['rerun_reason']}")
    outcome = "; ".join(outcome_bits)

    row = format_ledger_row(
        run_id=str(meta["run_id"]),
        started_at=str(meta.get("created_at") or ""),
        git_sha=meta.get("git_sha"),
        git_dirty=bool(meta.get("git_dirty", False)),
        config_hash=str(meta.get("config_hash") or ""),
        split=str(meta.get("split") or ""),
        systems=systems,
        n_questions=int(meta.get("n_questions") or 0),
        extraction=str(meta.get("extraction") or "?"),
        answer_mode=str(meta.get("answer_mode") or "?"),
        embedder=str(meta.get("embedder") or "?"),
        backend=meta.get("backend"),
        purpose=purpose or str(meta.get("purpose") or meta.get("split") or "eval"),
        outcome=outcome,
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(row)
    return path

