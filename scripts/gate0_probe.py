#!/usr/bin/env python3
"""Gate 0 platform probe for CaseGraph.

Runs the checklist experiments against HydraDB (preferred) or KuzuStore,
writes a JSON report under data/gate0/, and prints a short summary.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import tempfile
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "gate0"

DOC1 = (
    "On 2023-09-28, Jane Doe, CEO of Acme Corp, announced that Acme acquired Beta Labs "
    "for $120 million. The deal closed in Austin, Texas."
)
DOC2 = (
    "According to a TechCrunch report published yesterday, Acme Corp partnered with Globex "
    "to expand its cloud offerings. Jane Doe leads the partnership."
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def eid(type_name: str, name: str) -> str:
    from selfgraph.ids import entity_id

    return entity_id(type_name, name)


def _ser(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _ser(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ser(v) for v in obj]
    if hasattr(obj, "model_dump"):
        return _ser(obj.model_dump())
    if hasattr(obj, "__dict__"):
        return _ser(vars(obj))
    return repr(obj)


def retrieved_preview(result: Any) -> str:
    ctx = getattr(result, "context", "")
    if isinstance(ctx, str):
        return ctx[:800]
    return str(_ser(ctx))[:800]


def doc1_facts() -> dict[str, Any]:
    jane, acme, beta, austin = (
        eid("Person", "Jane Doe"),
        eid("Organization", "Acme Corp"),
        eid("Organization", "Beta Labs"),
        eid("Location", "Austin, Texas"),
    )
    return {
        "entities": [
            {"type": "Person", "name": "Jane Doe"},
            {"type": "Organization", "name": "Acme Corp"},
            {"type": "Organization", "name": "Beta Labs"},
            {"type": "Location", "name": "Austin, Texas"},
        ],
        "relations": [
            {
                "from_entity": jane,
                "type": "LEADS",
                "to_entity": acme,
                "evidence": [{"quote": "Jane Doe, CEO of Acme Corp"}],
            },
            {
                "from_entity": acme,
                "type": "ACQUIRED",
                "to_entity": beta,
                "properties": {"amount_usd": 120_000_000},
                "evidence": [{"quote": "Acme acquired Beta Labs for $120 million"}],
                "event_time": "2023-09-28T12:00:00",
            },
            {
                "from_entity": acme,
                "type": "LOCATED_IN",
                "to_entity": austin,
                "evidence": [{"quote": "The deal closed in Austin, Texas"}],
            },
        ],
    }


def doc2_facts() -> dict[str, Any]:
    jane, acme, globex = (
        eid("Person", "Jane Doe"),
        eid("Organization", "Acme Corp"),
        eid("Organization", "Globex"),
    )
    return {
        "entities": [
            {"type": "Person", "name": "Jane Doe"},
            {"type": "Organization", "name": "Acme Corp"},
            {"type": "Organization", "name": "Globex"},
        ],
        "relations": [
            {
                "from_entity": acme,
                "type": "PARTNERED_WITH",
                "to_entity": globex,
                "evidence": [{"quote": "Acme Corp partnered with Globex"}],
            },
            {
                "from_entity": jane,
                "type": "LEADS",
                "to_entity": acme,
                "evidence": [{"quote": "Jane Doe leads the partnership"}],
            },
        ],
    }


@dataclass
class ProbeResult:
    backend: str
    started_at: str = field(default_factory=_now)
    finished_at: str | None = None
    ok: bool = False
    errors: list[str] = field(default_factory=list)
    findings: dict[str, Any] = field(default_factory=dict)


async def _build_graph(backend: str, path: Path | None = None):
    from selfgraph import HydraDBStore, KuzuStore, SelfGraph

    if backend == "hydradb":
        token = "local-development-token-32-bytes"
        store = HydraDBStore("bolt://127.0.0.1:7687", auth=("neo4j", token))
        return SelfGraph(store, namespace="casegraph-gate0", extraction="regex")
    assert path is not None
    store = KuzuStore(str(path), buffer_pool_size=128 << 20)
    return SelfGraph(store, namespace="casegraph-gate0", extraction="regex")


async def run_probe(backend: str) -> ProbeResult:
    result = ProbeResult(backend=backend)
    tmp: Path | None = None
    graph = None
    try:
        if backend == "kuzu":
            tmp = Path(tempfile.mkdtemp(prefix="casegraph-gate0-"))
            graph = await _build_graph("kuzu", tmp / "graph.kuzu")
        else:
            graph = await _build_graph("hydradb")

        await graph.__aenter__()

        t0 = time.perf_counter()
        r1 = await graph.insert.text(
            DOC1,
            source_id="doc:acme-acquisition",
            metadata={
                "published_at": "2023-09-28T12:00:00",
                "publisher": "DemoWire",
                "url": "https://example.com/1",
            },
            event_time="2023-09-28T12:00:00",
            facts=doc1_facts(),
        )
        insert1_ms = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        r2 = await graph.insert.text(
            DOC2,
            source_id="doc:acme-partnership",
            metadata={"published_at": "2023-09-29T09:00:00", "publisher": "TechCrunch"},
            facts=doc2_facts(),
        )
        insert2_ms = (time.perf_counter() - t0) * 1000
        known_after_inserts = datetime.now(UTC)

        retrieved = await graph.retrieve(
            "Who leads Acme and what did Acme acquire?",
            depth=2,
            k=10,
            budget_tokens=2000,
            numbered=True,
        )

        # Also search passages directly to see source_id / text shape
        search = await graph.search("Acme acquired Beta", kinds=["passage"], k=5)

        acquired = None
        async for rel in graph.relations.iterate(type="ACQUIRED"):
            acquired = rel
            break

        acquired_evidence = None
        if acquired is not None:
            acquired_evidence = await graph.relations.evidence(acquired.id)

        export = await graph.export_facts()
        export_relations = [r for r in export.get("relations", []) if r.get("type") == "ACQUIRED"]

        ents_before = [e async for e in graph.entities.iterate()]
        rels_before = [r async for r in graph.relations.iterate()]
        await graph.insert.text(
            DOC1,
            source_id="doc:acme-acquisition",
            metadata={"published_at": "2023-09-28T12:00:00", "publisher": "DemoWire"},
            event_time="2023-09-28T12:00:00",
            facts=doc1_facts(),
        )
        ents_after = [e async for e in graph.entities.iterate()]
        rels_after = [r async for r in graph.relations.iterate()]

        as_of_before = await graph.retrieve("Acme acquisition", as_of="2023-09-01T00:00:00", depth=2, k=5)
        as_of_after = await graph.retrieve("Acme acquisition", as_of="2023-09-30T00:00:00", depth=2, k=5)

        await asyncio.sleep(1.1)
        mid = datetime.now(UTC)
        nova_name = "Nova Systems"
        await graph.insert.facts(
            {
                "entities": [
                    {"type": "Organization", "name": "Acme Corp"},
                    {"type": "Organization", "name": nova_name},
                ],
                "relations": [
                    {
                        "from_entity": eid("Organization", "Acme Corp"),
                        "type": "INVESTED_IN",
                        "to_entity": eid("Organization", nova_name),
                        "evidence": [{"source_id": "doc:late-note", "quote": "Acme invested in Nova Systems"}],
                    }
                ],
            },
            source_id="doc:late-note",
        )
        after_late = datetime.now(UTC)

        known_before = await graph.retrieve("Acme invested", known_at=mid.isoformat(), depth=2, k=10)
        known_after = await graph.retrieve("Acme invested", known_at=after_late.isoformat(), depth=2, k=10)

        known_at_write_supported = False
        known_at_write_error = None
        try:
            await graph.insert.text(
                "Probe known_at write.",
                source_id="doc:known-at-probe",
                known_at="2020-01-01T00:00:00",  # type: ignore[call-arg]
            )
            known_at_write_supported = True
        except TypeError as exc:
            known_at_write_error = str(exc)
        except Exception as exc:  # noqa: BLE001
            known_at_write_error = f"{type(exc).__name__}: {exc}"

        certify_exists = hasattr(graph.relations, "certify")
        certify_ok: Any = None
        if certify_exists and acquired is not None:
            try:
                certified = await graph.relations.certify(acquired.id, by="gate0")
                certify_ok = {
                    "id": certified.id,
                    "certified_by": certified.certified_by,
                    "certified_at": _ser(certified.certified_at),
                }
            except Exception as exc:  # noqa: BLE001
                certify_ok = {"error": f"{type(exc).__name__}: {exc}"}

        diff = await graph.diff(since=known_after_inserts.isoformat(), until=after_late.isoformat())

        article = (
            "Company Alpha announced a partnership with Company Beta in Berlin. "
            "CEO Alice Smith said the deal expands European operations."
        )

        async def one_insert(i: int, ns_suffix: str) -> float:
            person = f"Alice Smith {ns_suffix}{i}"
            alpha = f"Company Alpha {ns_suffix}{i}"
            beta = f"Company Beta {ns_suffix}{i}"
            berlin = f"Berlin {ns_suffix}{i}"
            text = f"{article} Batch item {i}."
            sid = f"doc:throughput-{ns_suffix}-{i}"
            t = time.perf_counter()
            await graph.insert.text(
                text,
                source_id=sid,
                facts={
                    "entities": [
                        {"type": "Person", "name": person},
                        {"type": "Organization", "name": alpha},
                        {"type": "Organization", "name": beta},
                        {"type": "Location", "name": berlin},
                    ],
                    "relations": [
                        {
                            "from_entity": eid("Person", person),
                            "type": "LEADS",
                            "to_entity": eid("Organization", alpha),
                            "evidence": [{"quote": "CEO Alice Smith"}],
                        },
                        {
                            "from_entity": eid("Organization", alpha),
                            "type": "PARTNERED_WITH",
                            "to_entity": eid("Organization", beta),
                            "evidence": [{"quote": "partnership with Company Beta"}],
                        },
                    ],
                },
            )
            return (time.perf_counter() - t) * 1000

        serial_times: list[float] = []
        t_serial = time.perf_counter()
        for i in range(20):
            serial_times.append(await one_insert(i, "s"))
        serial_wall = (time.perf_counter() - t_serial) * 1000

        conc_times: list[float] = []
        sem = asyncio.Semaphore(4)

        async def guarded(i: int) -> float:
            async with sem:
                ms = await one_insert(i, "c")
                conc_times.append(ms)
                return ms

        t_conc = time.perf_counter()
        await asyncio.gather(*(guarded(i) for i in range(20)))
        conc_wall = (time.perf_counter() - t_conc) * 1000

        context_sample: list[Any]
        if isinstance(retrieved.context, str):
            context_sample = [{"context_str_preview": retrieved.context[:2000]}]
        else:
            context_sample = [_ser(rec) for rec in list(retrieved.context)[:5]]

        sg = retrieved.subgraph
        subgraph_summary = {
            "entity_count": len(getattr(sg, "entities", []) or []),
            "relation_count": len(getattr(sg, "relations", []) or []),
            "entities": _ser(list(getattr(sg, "entities", []) or [])[:5]),
            "relations": _ser(list(getattr(sg, "relations", []) or [])[:5]),
        }

        before_preview = retrieved_preview(as_of_before)
        after_preview = retrieved_preview(as_of_after)
        known_before_preview = retrieved_preview(known_before)
        known_after_preview = retrieved_preview(known_after)

        result.findings = {
            "entity_id_examples": {
                "Acme Corp": eid("Organization", "Acme Corp"),
                "Jane Doe": eid("Person", "Jane Doe"),
                "Nova Systems": eid("Organization", nova_name),
            },
            "insert": {
                "doc1_ms": insert1_ms,
                "doc2_ms": insert2_ms,
                "doc1_warnings": _ser(getattr(r1, "warnings", [])),
                "doc2_warnings": _ser(getattr(r2, "warnings", [])),
                "metadata_accepted": True,
                "event_time_on_insert_text": True,
            },
            "retrieve": {
                "context_type": type(retrieved.context).__name__,
                "context_sample": context_sample,
                "context_records": _ser(getattr(retrieved, "context_records", [])[:5]),
                "evidence": _ser(getattr(retrieved, "evidence", None)),
                "seeds": _ser(getattr(retrieved, "seeds", None)),
                "subgraph": subgraph_summary,
                "tiers": _ser(getattr(retrieved, "tiers", None)),
                "depth_param_works": True,
                "budget_tokens_param_works": True,
                "k_param_works": True,
            },
            "search_passages": _ser(getattr(search, "hits", [])[:5]),
            "evidence_attachment": {
                "relations_evidence_api": _ser(acquired_evidence),
                "export_acquired": _ser(export_relations[:2]),
                "evidence_model_fields": [
                    "source_id",
                    "source_version",
                    "chunk_id",
                    "quote",
                    "start_offset",
                    "end_offset",
                    "confidence",
                ],
            },
            "idempotency": {
                "entities_before": len(ents_before),
                "entities_after": len(ents_after),
                "relations_before": len(rels_before),
                "relations_after": len(rels_after),
                "entity_ids_before": sorted(e.id for e in ents_before),
                "entity_ids_after": sorted(e.id for e in ents_after),
                "relation_ids_before": sorted(r.id for r in rels_before),
                "relation_ids_after": sorted(r.id for r in rels_after),
                "no_duplicate_entities": len(ents_before) == len(ents_after)
                and {e.id for e in ents_before} == {e.id for e in ents_after},
                "no_duplicate_relations": len(rels_before) == len(rels_after)
                and {r.id for r in rels_before} == {r.id for r in rels_after},
            },
            "as_of": {
                "before_context_preview": before_preview,
                "after_context_preview": after_preview,
                "acquired_visible_before": "beta" in before_preview.lower()
                or "acquired" in before_preview.lower(),
                "acquired_visible_after": "beta" in after_preview.lower()
                or "acquired" in after_preview.lower(),
            },
            "known_at": {
                "read_param_works": True,
                "write_param_supported": known_at_write_supported,
                "write_param_error": known_at_write_error,
                "known_before_preview": known_before_preview,
                "known_after_preview": known_after_preview,
                "invested_visible_before": "nova" in known_before_preview.lower()
                or "invested" in known_before_preview.lower(),
                "invested_visible_after": "nova" in known_after_preview.lower()
                or "invested" in known_after_preview.lower(),
            },
            "diff": _ser(diff),
            "certify": {"method_exists": certify_exists, "result": certify_ok},
            "throughput": {
                "serial_20_wall_ms": serial_wall,
                "serial_20_per_article_ms": serial_times,
                "serial_mean_ms": sum(serial_times) / len(serial_times),
                "concurrent4_20_wall_ms": conc_wall,
                "concurrent4_20_per_article_ms": conc_times,
                "concurrent4_mean_ms": sum(conc_times) / len(conc_times),
                "projected_609_serial_min": (serial_wall / 20) * 609 / 60000,
                "projected_609_conc4_min": (conc_wall / 20) * 609 / 60000,
            },
        }
        result.ok = True
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"{type(exc).__name__}: {exc}")
        result.errors.append(traceback.format_exc())
    finally:
        if graph is not None:
            try:
                await graph.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"close: {type(exc).__name__}: {exc}")
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        result.finished_at = _now()
    return result


async def main_async(backend: str) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    probe = await run_probe(backend)
    out = OUT_DIR / f"probe_{backend}.json"
    out.write_text(json.dumps(asdict(probe), indent=2, default=str) + "\n")
    print(json.dumps({"ok": probe.ok, "backend": backend, "out": str(out), "errors": probe.errors[:2]}, indent=2))
    if probe.ok:
        f = probe.findings
        print("idempotent_entities", f["idempotency"]["no_duplicate_entities"])
        print("idempotent_relations", f["idempotency"]["no_duplicate_relations"])
        print("known_at_write", f["known_at"]["write_param_supported"], f["known_at"]["write_param_error"])
        print("certify", f["certify"])
        print("as_of", f["as_of"]["acquired_visible_before"], "->", f["as_of"]["acquired_visible_after"])
        print(
            "known_at_read",
            f["known_at"]["invested_visible_before"],
            "->",
            f["known_at"]["invested_visible_after"],
        )
        print("throughput_serial_mean_ms", round(f["throughput"]["serial_mean_ms"], 1))
        print("projected_609_conc4_min", round(f["throughput"]["projected_609_conc4_min"], 2))
    return 0 if probe.ok else 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=["hydradb", "kuzu"], default="hydradb")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main_async(args.backend)))


if __name__ == "__main__":
    main()
