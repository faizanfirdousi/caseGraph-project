"""Register corpus documents into the L1 evidence store (§6.2 steps 1-3).

Registration is idempotent: re-running over the same corpus inserts no new rows.
The benchmark corpus is never removed; near-duplicates are annotated only.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from casegraph.ingestion.dedup import DedupItem, build_clusters
from casegraph.ingestion.normalize import chunk_text, normalize_body
from casegraph.storage.sqlite import EvidenceStore, content_hash, version_id_for


class SourceDoc(Protocol):
    """Anything with these attributes (e.g. ``evaluation.multihop.CorpusDoc``)."""

    document_id: str
    url: str
    title: str
    publisher: str
    published_at: str | None
    body: str


@dataclass
class RegisterReport:
    documents: int
    versions: int
    passages: int
    clusters: int
    derived_versions: int


def passage_id_for(version_id: str, ordinal: int) -> str:
    return hashlib.sha256(f"{version_id}|{ordinal}".encode()).hexdigest()[:24]


def version_id_for_body(document_id: str, body: str) -> str:
    """Version id from a raw body: normalize, hash, then compose.

    The single source of truth shared by L1 registration and the L2 graph build,
    so a document resolves to the same version id in both layers.
    """
    return version_id_for(document_id, content_hash(normalize_body(body)))


def register_corpus(
    store: EvidenceStore,
    docs: Iterable[SourceDoc],
    *,
    corpus: str = "bench",
    chunk_size: int = 512,
    overlap: int = 64,
    dedup_threshold: float = 0.8,
) -> RegisterReport:
    docs = list(docs)
    n_versions = 0
    n_passages = 0
    dedup_items: list[DedupItem] = []

    for doc in docs:
        body = normalize_body(doc.body)
        ch = content_hash(body)
        vid = version_id_for_body(doc.document_id, doc.body)

        store.execute(
            "INSERT OR IGNORE INTO documents"
            "(document_id, canonical_url, publisher, title, corpus) VALUES (?,?,?,?,?)",
            (doc.document_id, doc.url, doc.publisher, doc.title, corpus),
        )
        cur = store.execute(
            "INSERT OR IGNORE INTO document_versions"
            "(version_id, document_id, content_hash, body, published_at, retrieved_at, supersedes_version)"
            " VALUES (?,?,?,?,?,?,?)",
            (vid, doc.document_id, ch, body, doc.published_at, None, None),
        )
        n_versions += cur.rowcount

        for p in chunk_text(body, chunk_size=chunk_size, overlap=overlap):
            pid = passage_id_for(vid, p.ordinal)
            cur = store.execute(
                "INSERT OR IGNORE INTO passages"
                "(passage_id, version_id, ordinal, char_start, char_end, text) VALUES (?,?,?,?,?,?)",
                (pid, vid, p.ordinal, p.char_start, p.char_end, p.text),
            )
            n_passages += cur.rowcount

        dedup_items.append(
            DedupItem(version_id=vid, content_hash=ch, text=body, published_at=doc.published_at)
        )

    clusters = build_clusters(dedup_items, threshold=dedup_threshold)
    derived = 0
    for cluster in clusters:
        for member in cluster.members:
            store.execute(
                "INSERT OR IGNORE INTO dedup_clusters"
                "(cluster_id, version_id, role, similarity) VALUES (?,?,?,?)",
                (cluster.cluster_id, member.version_id, member.role, member.similarity),
            )
            derived += member.role == "derived"

    store.commit()
    return RegisterReport(
        documents=len(docs),
        versions=n_versions,
        passages=n_passages,
        clusters=len(clusters),
        derived_versions=derived,
    )


def main(argv: list[str] | None = None) -> None:
    """CLI: register the benchmark corpus into the L1 store (`make ingest`)."""
    import argparse

    import yaml

    parser = argparse.ArgumentParser(prog="casegraph.ingestion.register")
    parser.add_argument("--config", default="eval.yaml")
    parser.add_argument("--corpus", default="bench")
    args = parser.parse_args(argv)

    config = yaml.safe_load(Path(args.config).read_text())
    # Local import keeps the ingestion package free of an evaluation dependency at import time.
    from casegraph.evaluation.multihop import load_corpus

    docs = load_corpus(config["paths"]["multihop_corpus"])
    store = EvidenceStore(config["paths"]["sqlite"])
    report = register_corpus(
        store,
        docs,
        corpus=args.corpus,
        chunk_size=config.get("chunk_size", 512),
        overlap=config.get("chunk_overlap", 64),
    )
    store.close()
    print(
        f"ingested corpus={args.corpus} documents={report.documents} versions={report.versions} "
        f"passages={report.passages} clusters={report.clusters} derived={report.derived_versions}"
    )


if __name__ == "__main__":
    main()
