"""System G: the CaseGraph product pipeline, benchmarked under the same rules as A-F.

G is what the product's Ask does (``reasoning/incident_ask.py``):

* candidates = RRF fusion of BM25 passages and HydraDB/SelfGraph graph passages,
  fused per document (the product's ``D+BM25`` retriever);
* the LLM additionally sees the evidence-backed GRAPH FACTS (entity relations) from
  the same traversal, so it can connect passages across documents.

Fairness: the same answer model and prompt as A-F; the graph facts are counted
INSIDE the shared ``context_budget_tokens`` (the passage budget shrinks by their size),
and the same ``pack_k`` document cap applies. Graph facts are never citable, so the
citation metrics still score only passage quotes.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from casegraph.reasoning.incident_ask import collect_graph_path, graph_facts_block
from casegraph.retrieval.packer import PackedContext, estimate_tokens, pack_candidates
from casegraph.retrieval.protocol import PassageCandidate, PassageRecord, RetrievalRequest

MAX_FACT_TOKENS = 600


class QueryCapturingGateway:
    """Gateway proxy that remembers each query's SelfGraph result (runs are sequential)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.by_query: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def retrieve(self, query: str | None = None, *args: Any, **kwargs: Any) -> Any:
        result = await self._inner.retrieve(query, *args, **kwargs)
        if query is not None:
            self.by_query[query] = result
        return result


class ProductRetriever:
    system_id = "G"

    def __init__(
        self,
        fusion: Any,
        capturing: QueryCapturingGateway,
        records: list[PassageRecord],
        *,
        include_facts: bool = True,
    ) -> None:
        self.fusion = fusion
        self.capturing = capturing
        self.records = records
        # False = ablation H: the same BM25+graph retrieval, without the GRAPH FACTS block.
        self.include_facts = include_facts

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        return await self.fusion.retrieve(request)

    async def facts_block(self, query: str) -> str:
        if not self.include_facts:
            return ""
        result = self.capturing.by_query.get(query)
        path = await collect_graph_path(self.capturing, result, records=self.records)
        block = graph_facts_block(path)
        # Keep the facts bounded so they cannot crowd out passages.
        while block and estimate_tokens(block) > MAX_FACT_TOKENS and len(path) > 1:
            path = path[:-1]
            block = graph_facts_block(path)
        return block


async def pack_product(
    retriever: ProductRetriever,
    query: str,
    candidates: list[PassageCandidate],
    *,
    budget_tokens: int,
    include_header: bool,
    origin_by_document: dict[str, str],
    max_documents: int,
) -> PackedContext:
    block = await retriever.facts_block(query)
    fact_tokens = estimate_tokens(block) if block else 0
    packed = pack_candidates(
        candidates,
        budget_tokens=max(0, budget_tokens - fact_tokens),
        include_header=include_header,
        origin_by_document=origin_by_document,
        max_documents=max_documents,
    )
    if not block:
        return packed
    return replace(
        packed,
        context_text=f"{packed.context_text}\n\n{block}",
        token_estimate=packed.token_estimate + fact_tokens,
        extras={**packed.extras, "graph_fact_tokens": fact_tokens},
    )
