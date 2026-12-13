"""Reciprocal rank fusion and the hybrid systems E and F (§7.2).

RRF with a fixed k = 60 and no tuned weights: each component score is logged
separately so any result can be explained. E fuses A+B; F fuses B+D.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from casegraph.retrieval.protocol import PassageCandidate, RetrievalRequest, Retriever


def rrf_fuse(
    runs: list[list[PassageCandidate]],
    *,
    k: int = 60,
    key: Callable[[PassageCandidate], str] | None = None,
    system: str = "",
) -> list[PassageCandidate]:
    """Fuse ranked runs by reciprocal rank. ``key`` defaults to passage identity."""
    key_fn = key or (lambda c: c.passage_id)
    fused: dict[str, float] = {}
    representative: dict[str, PassageCandidate] = {}
    for run in runs:
        for rank, cand in enumerate(run, start=1):
            identity = key_fn(cand)
            fused[identity] = fused.get(identity, 0.0) + 1.0 / (k + rank)
            representative.setdefault(identity, cand)

    ordered = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))
    out: list[PassageCandidate] = []
    for identity, score in ordered:
        cand = representative[identity]
        out.append(replace(cand, score=score, system=system or cand.system))
    return out


class FusionRetriever:
    """Compose several retrievers with RRF; run at passage or document level."""

    def __init__(
        self,
        system_id: str,
        retrievers: list[Retriever],
        *,
        k: int = 60,
        key: Callable[[PassageCandidate], str] | None = None,
    ) -> None:
        self.system_id = system_id
        self.retrievers = retrievers
        self.k = k
        self.key = key

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        runs = [await r.retrieve(request) for r in self.retrievers]
        return rrf_fuse(runs, k=self.k, key=self.key, system=self.system_id)


def by_document(cand: PassageCandidate) -> str:
    return cand.document_id
