"""System A — BM25 over fixed-size chunks (§8.1).

Uses ``bm25s`` over the shared chunking stored in L1. Ranked by BM25 score.
"""

from __future__ import annotations

from typing import Any

import bm25s

from casegraph.retrieval.protocol import PassageCandidate, PassageRecord, RetrievalRequest


def _arrays(results: Any) -> tuple[Any, Any]:
    """Return (doc_index_matrix, score_matrix) across bm25s return shapes."""
    docs = getattr(results, "documents", None)
    scores = getattr(results, "scores", None)
    if docs is None or scores is None:
        docs, scores = results[0], results[1]
    return docs, scores


def candidate_from_record(rec: PassageRecord, score: float, system: str) -> PassageCandidate:
    return PassageCandidate(
        document_id=rec.document_id,
        version_id=rec.version_id,
        passage_id=rec.passage_id,
        text=rec.text,
        score=float(score),
        publisher=rec.publisher,
        published_at=rec.published_at,
        system=system,
    )


class BM25Retriever:
    system_id = "A"

    def __init__(self, records: list[PassageRecord], *, k1: float = 1.5, b: float = 0.75) -> None:
        self.records = list(records)
        self._bm25: bm25s.BM25 | None = None
        if self.records:
            tokens = bm25s.tokenize(
                [r.text for r in self.records], stopwords="en", show_progress=False
            )
            self._bm25 = bm25s.BM25(k1=k1, b=b)
            self._bm25.index(tokens, show_progress=False)

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        if not self.records or self._bm25 is None:
            return []
        k = min(request.top_k, len(self.records))
        query_tokens = bm25s.tokenize(request.query, stopwords="en", show_progress=False)
        results = self._bm25.retrieve(query_tokens, k=k, show_progress=False)
        docs, scores = _arrays(results)
        out: list[PassageCandidate] = []
        for idx, score in zip(docs[0], scores[0]):
            rec = self.records[int(idx)]
            if score <= 0:
                continue
            out.append(candidate_from_record(rec, float(score), self.system_id))
        return out
