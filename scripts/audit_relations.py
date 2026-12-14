"""Sample relations from the built graph for hand-auditing (§8.6).

Publishes raw counts, not just a percentage (§8.6). For each sampled relation the
auditor records four verdicts: the entity types are right, the evidence quote is
real, the passage supports the relation, and the two endpoints were not wrongly
merged.

This script only reads. It never writes the graph or the corpus store. The
evidence quote is whichever snippet SelfGraph retained for the relation; when a
relation carries offsets but no quote, that is reported as such (it is itself an
extraction-quality finding, not a bug in this script).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _quote_of(evidence: Any) -> str | None:
    quote = _get(evidence, "quote")
    return quote if quote else None


async def _gather(gw: Any, n: int, seed: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    entity_names: dict[str, tuple[str, str]] = {}
    async for e in gw.graph.entities.iterate():
        entity_names[_get(e, "id")] = (_get(e, "type"), _get(e, "name"))

    relations: list[Any] = [r async for r in gw.graph.relations.iterate()]
    relation_type_counts = Counter(_get(r, "type") for r in relations)

    rng = random.Random(seed)
    sample = rng.sample(relations, min(n, len(relations))) if relations else []

    rows: list[dict[str, Any]] = []
    for r in sample:
        rid = _get(r, "id")
        evidence = _as_list(await gw.relation_evidence(rid))
        quotes = [_quote_of(ev) for ev in evidence]
        from_id = _get(r, "from_entity")
        to_id = _get(r, "to_entity")
        rows.append(
            {
                "relation_id": rid,
                "type": _get(r, "type"),
                "from_id": from_id,
                "from": entity_names.get(from_id, ("?", "?")),
                "to_id": to_id,
                "to": entity_names.get(to_id, ("?", "?")),
                "event_time": _get(r, "event_time"),
                "is_current": _get(r, "is_current"),
                "source_count": _get(r, "source_count"),
                "evidence_count": len(evidence),
                "quotes": [q for q in quotes if q],
                "evidence_offsets": [
                    {"start": _get(ev, "start_offset"), "end": _get(ev, "end_offset")}
                    for ev in evidence
                ],
                # Verdicts left blank for the human auditor.
                "v_entity_types_ok": "",
                "v_quote_real": "",
                "v_passage_supports": "",
                "v_merge_error": "",
                "notes": "",
            }
        )

    summary = {
        "total_relations": len(relations),
        "total_entities": len(entity_names),
        "relation_types": dict(relation_type_counts.most_common()),
        "sampled": len(rows),
        "sampled_with_quote": sum(1 for r in rows if r["quotes"]),
        "sampled_single_source": sum(1 for r in rows if (r["source_count"] or 0) <= 1),
    }
    return rows, summary


def _render(rows: list[dict[str, Any]], summary: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# Relation extraction audit")
    lines.append("")
    lines.append(f"- Total relations in graph: {summary['total_relations']}")
    lines.append(f"- Total entities in graph: {summary['total_entities']}")
    lines.append(f"- Sampled: {summary['sampled']} (single-source: {summary['sampled_single_source']})")
    lines.append(f"- Sampled rows carrying an evidence quote: {summary['sampled_with_quote']}")
    lines.append("")
    lines.append("Relation-type counts (whole graph):")
    lines.append("")
    lines.append("| type | count |")
    lines.append("| --- | --- |")
    for rtype, count in summary["relation_types"].items():
        lines.append(f"| {rtype} | {count} |")
    lines.append("")
    lines.append("Footnotes: verdict columns are for the human auditor to fill.")
    lines.append("")
    for i, row in enumerate(rows, 1):
        from_label = f"{row['from'][0]}:{row['from'][1]}"
        to_label = f"{row['to'][0]}:{row['to'][1]}"
        lines.append(f"## {i}. `{row['type']}`  ({row['relation_id'][:12]}…)")
        lines.append("")
        lines.append(f"- endpoints: `{from_label}` -> `{to_label}`")
        lines.append(
            f"- current={row['is_current']}  source_count={row['source_count']}  "
            f"evidence={row['evidence_count']}  event_time={row['event_time']}"
        )
        if row["quotes"]:
            for q in row["quotes"]:
                lines.append(f"- quote: “{q}”")
        elif row["evidence_offsets"]:
            lines.append(f"- quote: _none stored_; offsets={row['evidence_offsets']}")
        else:
            lines.append("- quote: _no evidence recorded_")
        lines.append(
            "- verdict: entity_types_ok=☐  quote_real=☐  passage_supports=☐  merge_error=☐"
        )
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="audit_relations")
    parser.add_argument("--config", default="benchmark/configs/eval.yaml")
    parser.add_argument("--n", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="data/audit/relations_audit.md")
    parser.add_argument("--json-out", default="data/audit/relations_audit.jsonl")
    args = parser.parse_args(argv)

    from casegraph.config import load_env
    from casegraph.graph.gateway import GraphGateway

    load_env()

    async def run() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        gw = GraphGateway.from_eval_yaml(args.config)
        async with gw:
            return await _gather(gw, args.n, args.seed)

    rows, summary = asyncio.run(run())

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_render(rows, summary))
    if args.json_out:
        json_out = Path(args.json_out)
        json_out.parent.mkdir(parents=True, exist_ok=True)
        with json_out.open("w") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
    meta_out = out.with_suffix(".summary.json")
    meta_out.write_text(json.dumps(summary, indent=2) + "\n")

    print(f"relations={summary['total_relations']} entities={summary['total_entities']} "
          f"sampled={summary['sampled']} with_quote={summary['sampled_with_quote']}")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
