"""Build the L2 knowledge graph from the L1 corpus (§6.3, execution plan stage 2).

Every document version's normalized body is inserted into SelfGraph with
``source_id = version_id``, then the SelfGraph ``source_version`` -> CaseGraph
``version_id`` mapping is recorded on disk. Graph retrieval (system D) needs that
map to resolve graph evidence back to documents, because SelfGraph passage ids
are not CaseGraph document ids (Gate 0 §3.1).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from casegraph.config import (
    StubNotAllowedError,
    load_env,
    require_openai_api_key,
    resolve_modes,
)
from casegraph.graph.gateway import GraphGateway
from casegraph.ingestion.normalize import normalize_body
from casegraph.ingestion.register import version_id_for_body


def source_map_path(config: dict[str, Any]) -> Path:
    return Path(config.get("store", {}).get("source_map", "data/graphs/source_map.json"))


async def build_graph(
    config_path: str | Path = "eval.yaml",
    *,
    limit: int | None = None,
    extraction_override: str | None = None,
    allow_stub: bool = False,
) -> dict[str, Any]:
    load_env()
    config = yaml.safe_load(Path(config_path).read_text())
    modes = resolve_modes(config, extraction=extraction_override)
    if modes.extraction != "llm" and not allow_stub:
        raise StubNotAllowedError(
            f"Graph build with extraction={modes.extraction!r} requires --allow-stub."
        )
    if modes.extraction == "llm":
        require_openai_api_key("build_graph (extraction=llm)")

    # Local import keeps the graph package free of an evaluation dependency at import time.
    from casegraph.evaluation.multihop import load_corpus

    docs = load_corpus(config["paths"]["multihop_corpus"])
    if limit is not None:
        docs = docs[:limit]

    mapping: dict[str, str] = {}
    gateway = GraphGateway.from_eval_yaml(config_path, extraction_override=modes.extraction)
    start = time.monotonic()
    async with gateway:
        for i, doc in enumerate(docs, 1):
            body = normalize_body(doc.body)
            version_id = version_id_for_body(doc.document_id, doc.body)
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
            mapping[result.source_version] = version_id
            if i % 25 == 0 or i == len(docs):
                elapsed = time.monotonic() - start
                print(
                    f"  {i}/{len(docs)} docs  {elapsed:.1f}s  ({elapsed / i:.3f}s/doc)",
                    file=sys.stderr,
                    flush=True,
                )

    out = source_map_path(config)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(mapping, indent=2, sort_keys=True) + "\n")
    meta_path = out.with_name("graph_meta.json")
    meta_path.write_text(
        json.dumps(
            {
                "backend": gateway.backend,
                "graph": gateway.graph_description,
                "extraction": modes.extraction,
                "documents": len(docs),
                "sources": len(mapping),
            },
            indent=2,
        )
        + "\n"
    )
    return {
        "documents": len(docs),
        "sources": len(mapping),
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
    args = parser.parse_args(argv)
    result = asyncio.run(
        build_graph(
            args.config,
            limit=args.limit,
            extraction_override=args.extraction,
            allow_stub=args.allow_stub,
        )
    )
    print(
        f"built graph documents={result['documents']} sources={result['sources']} -> {result['path']}"
    )


if __name__ == "__main__":
    main()
