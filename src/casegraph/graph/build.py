"""Build the L2 knowledge graph from the L1 corpus (§6.3, execution plan stage 2).

Every document version's normalized body is inserted into SelfGraph with
``source_id = version_id``, then the SelfGraph ``source_version`` -> CaseGraph
``version_id`` mapping is recorded on disk. Graph retrieval (system D) needs that
map to resolve graph evidence back to documents, because SelfGraph passage ids
are not CaseGraph document ids (Gate 0 §3.1).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import tiktoken
import yaml

from casegraph.config import (
    StubNotAllowedError,
    load_env,
    require_api_key,
    resolve_modes,
)
from casegraph.graph.gateway import GraphGateway
from casegraph.ingestion.normalize import normalize_body
from casegraph.ingestion.register import version_id_for_body


def source_map_path(config: dict[str, Any]) -> Path:
    return Path(config.get("store", {}).get("source_map", "data/graphs/source_map.json"))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def estimate_build_cost(
    config_path: str | Path = "eval.yaml",
    *,
    limit: int | None = None,
    passes: int = 2,
) -> dict[str, Any]:
    """Dry-run token and USD cost estimate for LLM extraction on the corpus."""
    from selfgraph.extraction.chunking import chunk_text

    from casegraph.evaluation.multihop import load_corpus

    config = yaml.safe_load(Path(config_path).read_text())
    docs = load_corpus(config["paths"]["multihop_corpus"])
    if limit is not None:
        docs = docs[:limit]

    enc = tiktoken.get_encoding("cl100k_base")
    body_tokens = 0
    total_chunks = 0
    for doc in docs:
        norm = normalize_body(doc.body)
        body_tokens += len(enc.encode(norm))
        total_chunks += len(chunk_text(norm))

    prompt_overhead_per_chunk = 140 * passes
    est_input_tokens = body_tokens * passes + total_chunks * prompt_overhead_per_chunk
    est_output_tokens = total_chunks * (110 * passes)
    # gpt-4o-mini: $0.15 / 1M input tokens, $0.60 / 1M output tokens
    est_cost_usd = (est_input_tokens / 1_000_000) * 0.15 + (est_output_tokens / 1_000_000) * 0.60
    return {
        "documents": len(docs),
        "body_tokens": body_tokens,
        "chunks": total_chunks,
        "passes": passes,
        "est_input_tokens": est_input_tokens,
        "est_output_tokens": est_output_tokens,
        "est_cost_usd": round(est_cost_usd, 4),
    }


async def build_graph(
    config_path: str | Path = "eval.yaml",
    *,
    limit: int | None = None,
    extraction_override: str | None = None,
    allow_stub: bool = False,
    kuzu_path: str | None = None,
    source_map_out: str | None = None,
    buffer_mb: int | None = None,
    resume: bool = True,
    concurrency: int = 1,
) -> dict[str, Any]:
    load_env()
    config = yaml.safe_load(Path(config_path).read_text())
    modes = resolve_modes(config, extraction=extraction_override)
    if modes.extraction != "llm" and not allow_stub:
        raise StubNotAllowedError(
            f"Graph build with extraction={modes.extraction!r} requires --allow-stub."
        )
    if modes.extraction == "llm":
        ext_model = (config.get("extraction") or {}).get("model", "gpt-4o-mini")
        require_api_key(f"build_graph (extraction=llm, model={ext_model})", model=str(ext_model))

    # Local import keeps the graph package free of an evaluation dependency at import time.
    from casegraph.evaluation.multihop import load_corpus

    docs = load_corpus(config["paths"]["multihop_corpus"])
    if limit is not None:
        docs = docs[:limit]

    out = Path(source_map_out) if source_map_out else source_map_path(config)
    mapping: dict[str, str] = {}
    if resume and out.exists():
        mapping = json.loads(out.read_text())

    gateway = GraphGateway.from_eval_yaml(
        config_path,
        extraction_override=modes.extraction,
        kuzu_path_override=kuzu_path,
        kuzu_buffer_mb_override=buffer_mb,
    )
    start = time.monotonic()
    skipped = 0
    inserted = 0
    async with gateway:
        existing_sources = set(await gateway.list_source_ids()) if resume else set()
        mapped_versions = set(mapping.values())
        pending_total = len(docs)
        todo = []
        for doc in docs:
            version_id = version_id_for_body(doc.document_id, doc.body)
            if resume and version_id in existing_sources and version_id in mapped_versions:
                skipped += 1
                continue
            todo.append((doc, version_id))
        pending_total = len(todo)
        # Doc-level concurrency: LLM extraction dominates wall time (~13 s/doc serial);
        # SelfGraph writes are idempotent upserts keyed by deterministic entity ids.
        sem = asyncio.Semaphore(max(1, concurrency))
        lock = asyncio.Lock()
        done = 0

        async def _one(doc: Any, version_id: str) -> None:
            nonlocal inserted, done
            async with sem:
                body = normalize_body(doc.body)
                result = await gateway.insert_text(
                    body,
                    source_id=version_id,
                    metadata={
                        "publisher": doc.publisher,
                        "published_at": doc.published_at,
                        "title": doc.title,
                        "url": doc.url,
                        "document_id": doc.document_id,
                    },
                )
            async with lock:
                mapping[result.source_version] = version_id
                mapped_versions.add(version_id)
                inserted += 1
                done += 1
                if inserted % 25 == 0 or done == pending_total:
                    _atomic_write_json(out, mapping)
                    elapsed = time.monotonic() - start
                    rate = elapsed / inserted
                    remaining = pending_total - done
                    projected_rem = remaining * rate
                    print(
                        f"  [{done}/{pending_total}] inserted={inserted} skipped={skipped} "
                        f"elapsed={elapsed:.1f}s ({rate:.2f}s/doc) "
                        f"projected_total={(elapsed + projected_rem) / 60:.1f}m "
                        f"(rem={projected_rem / 60:.1f}m)",
                        file=sys.stderr,
                        flush=True,
                    )

        await asyncio.gather(*(_one(d, v) for d, v in todo))

        _atomic_write_json(out, mapping)
        source_check = await gateway.verify_sources(mapping, strict=True)

    meta_path = out.with_name(f"{out.stem}_meta.json")
    _atomic_write_json(
        meta_path,
        {
            "backend": gateway.backend,
            "graph": gateway.graph_description,
            "extraction": modes.extraction,
            "extraction_model": (config.get("extraction") or {}).get("model")
            if modes.extraction == "llm"
            else None,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "documents": len(docs),
            "sources": len(mapping),
            "source_check_missing": len(source_check["missing"]),
        },
    )
    return {
        "documents": len(docs),
        "sources": len(mapping),
        "inserted": inserted,
        "skipped": skipped,
        "path": str(out),
        "extraction": modes.extraction,
    }


def main(argv: list[str] | None = None) -> None:
    import asyncio

    parser = argparse.ArgumentParser(prog="casegraph.graph.build")
    parser.add_argument("--config", default="eval.yaml")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--extraction", choices=["llm", "regex"], default=None)
    parser.add_argument("--allow-stub", action="store_true")
    parser.add_argument("--kuzu-path", default=None)
    parser.add_argument("--source-map", default=None)
    parser.add_argument("--buffer-mb", type=int, default=None)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.dry_run:
        est = estimate_build_cost(args.config, limit=args.limit)
        print(json.dumps(est, indent=2))
        return

    result = asyncio.run(
        build_graph(
            args.config,
            limit=args.limit,
            extraction_override=args.extraction,
            allow_stub=args.allow_stub,
            kuzu_path=args.kuzu_path,
            source_map_out=args.source_map,
            buffer_mb=args.buffer_mb,
            resume=not args.no_resume,
            concurrency=args.concurrency,
        )
    )
    print(
        f"built graph documents={result['documents']} sources={result['sources']} "
        f"(inserted={result['inserted']} skipped={result['skipped']}) -> {result['path']}"
    )


if __name__ == "__main__":
    main()
