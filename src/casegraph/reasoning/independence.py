"""Source independence clustering summary (§7.9)."""

from __future__ import annotations

from dataclasses import dataclass, field

from casegraph.storage.sqlite import EvidenceStore


@dataclass
class ClusterSummary:
    cluster_id: str
    origin_document_id: str
    origin_publisher: str | None
    document_ids: list[str] = field(default_factory=list)


@dataclass
class IndependenceReport:
    article_count: int
    independent_cluster_count: int
    clusters: list[ClusterSummary]
    badge: str


def summarize_independence(store: EvidenceStore, document_ids: list[str]) -> IndependenceReport:
    """Count distinct articles vs independent dedup clusters for the cited/packed documents."""
    unique_docs = list(dict.fromkeys(d for d in document_ids if d))
    if not unique_docs:
        return IndependenceReport(
            article_count=0,
            independent_cluster_count=0,
            clusters=[],
            badge="0 articles (0 independent source clusters)",
        )

    placeholders = ",".join("?" for _ in unique_docs)
    rows = store.execute(
        f"""
        SELECT d.document_id, d.publisher, dc.cluster_id, dc.role
        FROM documents d
        JOIN document_versions dv ON dv.document_id = d.document_id
        LEFT JOIN dedup_clusters dc ON dc.version_id = dv.version_id
        WHERE d.document_id IN ({placeholders})
        ORDER BY d.document_id
        """,
        tuple(unique_docs),
    ).fetchall()

    # Also fetch the origin document of each involved cluster (even if a derived copy was cited)
    cluster_ids = sorted({r["cluster_id"] for r in rows if r["cluster_id"]})
    origin_by_cluster: dict[str, tuple[str, str | None]] = {}
    if cluster_ids:
        c_ph = ",".join("?" for _ in cluster_ids)
        orows = store.execute(
            f"""
            SELECT dc.cluster_id, d.document_id, d.publisher
            FROM dedup_clusters dc
            JOIN document_versions dv ON dv.version_id = dc.version_id
            JOIN documents d ON d.document_id = dv.document_id
            WHERE dc.cluster_id IN ({c_ph}) AND dc.role = 'origin'
            """,
            tuple(cluster_ids),
        ).fetchall()
        for orow in orows:
            origin_by_cluster[orow["cluster_id"]] = (orow["document_id"], orow["publisher"])

    grouped: dict[str, ClusterSummary] = {}
    for row in rows:
        doc_id = row["document_id"]
        cid = row["cluster_id"] or f"solo:{doc_id}"
        if cid not in grouped:
            orig_doc, orig_pub = origin_by_cluster.get(cid, (doc_id, row["publisher"]))
            grouped[cid] = ClusterSummary(
                cluster_id=cid,
                origin_document_id=orig_doc,
                origin_publisher=orig_pub,
            )
        if doc_id not in grouped[cid].document_ids:
            grouped[cid].document_ids.append(doc_id)

    n_articles = len(unique_docs)
    n_clusters = len(grouped)
    art_word = "article" if n_articles == 1 else "articles"
    cl_word = "independent source cluster" if n_clusters == 1 else "independent source clusters"
    badge = f"Supported by {n_articles} {art_word} ({n_clusters} {cl_word})"
    return IndependenceReport(
        article_count=n_articles,
        independent_cluster_count=n_clusters,
        clusters=list(grouped.values()),
        badge=badge,
    )

