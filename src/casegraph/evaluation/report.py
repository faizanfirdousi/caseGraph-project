"""Markdown report generation for a frozen eval run (§8.8, §9.2 Results page)."""

from __future__ import annotations

import math

METRIC_COLUMNS = [
    ("accuracy", "Acc"),
    ("recall_at_5", "Recall@5"),
    ("precision_at_5", "Prec@5"),
    ("mrr", "MRR"),
    ("multi_source", "Multi-src"),
    ("citation_precision", "Cit.Prec"),
]


def _nan(value: float) -> bool:
    return math.isnan(value)


def _fmt_ci(metric: tuple[float, float, float] | None) -> str:
    if not metric:
        return "—"
    value, lo, hi = metric
    if _nan(value):
        return "—"
    return f"{value:.3f} [{lo:.3f}, {hi:.3f}]"


def _fmt_scalar(value: float | None, digits: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, int):
        return str(value)
    if _nan(value):
        return "—"
    return f"{value:.{digits}f}"


def _table(systems: list[str], aggregates: dict[str, dict]) -> list[str]:
    header = (
        "| System | "
        + " | ".join(label for _, label in METRIC_COLUMNS)
        + " | Citations | Abst.% | Null-R | Null-P |"
    )
    sep = "| --- | " + " | ".join("---" for _ in METRIC_COLUMNS) + " | --- | --- | --- | --- |"
    lines = [header, sep]
    for system in systems:
        agg = aggregates.get(system)
        if agg is None:
            continue
        cells = [_fmt_ci(agg.get(key)) for key, _ in METRIC_COLUMNS]
        cells.append(_fmt_scalar(agg.get("citations_made"), 0))
        abst = agg.get("abstention_rate")
        cells.append(f"{abst * 100:.1f}%" if abst is not None and not _nan(abst) else "—")
        cells.append(_fmt_scalar(agg.get("null_recall")))
        cells.append(_fmt_scalar(agg.get("null_precision")))
        lines.append(f"| {system} | " + " | ".join(cells) + " |")
    return lines


def render_report(data: dict) -> str:
    meta = data["meta"]
    systems = meta["systems"]
    lines: list[str] = []
    lines.append(f"# CaseGraph evaluation report — split `{meta['split']}`")
    lines.append("")
    lines.append(f"- Run: `{meta['run_id']}`  ·  created {meta['created_at']}")
    lines.append(
        f"- Systems: {', '.join(systems)}  ·  questions: {meta['n_questions']}"
        f"  ·  pack_k: {meta.get('pack_k', 5)}"
    )
    lines.append(
        f"- Backend: `{meta.get('backend') or '—'}`  ·  graph: `{meta.get('graph') or '—'}`"
    )
    lines.append(
        f"- Extraction: `{meta.get('extraction', '?')}`  ·  answerer: `{meta.get('answer_mode', '?')}`"
        f"  ·  answer model: `{meta.get('model', '?')}`  ·  embedder: `{meta.get('embedder', '?')}`"
    )
    git_label = meta.get("git_sha") or "n/a"
    if meta.get("git_sha") and meta.get("git_dirty"):
        git_label += "-dirty"
    lines.append(
        f"- Config hash: `{meta['config_hash']}`  ·  source_map: `{meta.get('source_map_hash') or 'n/a'}`"
        f"  ·  git: `{git_label}`"
    )
    if meta.get("rerun_reason"):
        lines.append(f"- Rerun reason: `{meta['rerun_reason']}`")
    lines.append("")
    non_default = meta.get("non_default") or []
    if non_default:
        lines.append(
            "> **NOT RESULTS.** This run uses non-default components: "
            + "; ".join(non_default)
            + ". Per working rule 5 these numbers must not be cited as results."
        )
        lines.append("")
    lines.append(
        "> Split is **self-defined** and stratified (MultiHop-RAG has no official split; Gate 0). "
        "Per-type samples are small, so per-type numbers are indicative, not conclusive. "
        "Cit.Prec is computed strictly over answers that cite (`citations_made` shown separately). "
        "Null precision/recall count abstention as positive."
    )
    lines.append("")

    lines.append("## Overall (macro-average across the four query types)")
    lines.append("")
    lines.append("Values are the mean of the four per-type means; the 95% interval is a pooled bootstrap")
    lines.append("over per-question values and is shown for reference.")
    lines.append("")
    lines.extend(_table(systems, data["overall"]))
    lines.append("")

    diagnostics = data.get("diagnostics") or {}
    diag_names = list((diagnostics.get("overall") or {}).keys())
    if diag_names:
        lines.append("## Diagnostics (diagnostic, not a system — excluded from rankings)")
        lines.append("")
        lines.extend(_table(diag_names, diagnostics["overall"]))
        lines.append("")

    for qtype, aggregates in data["by_type"].items():
        lines.append(f"## Type: `{qtype}`")
        lines.append("")
        merged = dict(aggregates)
        diag_type = (diagnostics.get("by_type") or {}).get(qtype) or {}
        labels = list(systems)
        for dname in diag_names:
            if dname in diag_type:
                label = f"{dname} (diagnostic)"
                merged[label] = diag_type[dname]
                labels.append(label)
        lines.extend(_table(labels, merged))
        lines.append("")

    comparisons = data.get("comparisons") or []
    if comparisons:
        lines.append("## Primary comparisons (paired bootstrap on per-question correctness)")
        lines.append("")
        lines.append(
            "Difference of accuracy (`a − b`); a difference is called meaningful only if its "
            "95% paired bootstrap interval excludes zero (§8.7 / PROTOCOL §4)."
        )
        lines.append("")
        lines.append("| Comparison | Δ Acc | 95% CI | Meaningful |")
        lines.append("| --- | --- | --- | --- |")
        for comp in comparisons:
            mark = "yes" if comp.get("meaningful") else "no"
            lines.append(
                f"| {comp['a']} − {comp['b']} | {comp['diff']:+.3f} | "
                f"[{comp['lo']:+.3f}, {comp['hi']:+.3f}] | {mark} |"
            )
        lines.append("")

    lines.append("## Latency and cost")
    lines.append("")
    lines.append("| System | p50 ms | p95 ms | cost/query (USD) |")
    lines.append("| --- | --- | --- | --- |")
    for system in systems:
        agg = data["overall"].get(system)
        if agg is None:
            continue
        lines.append(
            f"| {system} | {_fmt_scalar(agg.get('latency_p50'), 1)} | "
            f"{_fmt_scalar(agg.get('latency_p95'), 1)} | {_fmt_scalar(agg.get('cost_mean'), 5)} |"
        )
    for dname in diag_names:
        agg = diagnostics["overall"].get(dname)
        if agg is None:
            continue
        lines.append(
            f"| {dname} (diagnostic) | {_fmt_scalar(agg.get('latency_p50'), 1)} | "
            f"{_fmt_scalar(agg.get('latency_p95'), 1)} | {_fmt_scalar(agg.get('cost_mean'), 5)} |"
        )
    lines.append("")
    return "\n".join(lines) + "\n"
