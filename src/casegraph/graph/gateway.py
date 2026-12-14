"""GraphGateway — the only module that imports selfgraph.

Wraps reads/writes, records raw responses for tests, and isolates Gate 0 surprises.
"""

from __future__ import annotations

import asyncio
import json
import os
from bisect import bisect_right
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self

# selfgraph is imported only here (and in scripts/gate0_probe.py for platform probes).
import selfgraph._ops as _sg_ops
import selfgraph.retrieval as _sg_retrieval
from selfgraph import HydraDBStore, KuzuStore, SelfGraph, SyncSelfGraph
from selfgraph.ids import entity_id as sg_entity_id

from casegraph.config import VALID_EXTRACTION_MODES, require_api_key

Backend = Literal["hydradb", "kuzu"]


class GraphSourceError(RuntimeError):
    """Raised when the graph does not contain the sources a run expects.

    Signals that the graph was built on a different backend or from a different
    corpus than ``source_map.json`` describes. Phase 0 requires this to abort
    loudly rather than silently read a partial graph.
    """


@dataclass
class GatewayConfig:
    backend: Backend = "hydradb"
    uri: str = "bolt://127.0.0.1:7687"
    auth_token: str | None = None
    namespace: str = "casegraph"
    kuzu_path: str = "data/graphs/dev.kuzu"
    # Embedded KuzuStore buffer pool (MB); kept modest by default so parallel
    # processes do not exhaust RAM (override higher only for full-corpus builds).
    kuzu_buffer_mb: int = 256
    # Entity-resolution mode ("exact" avoids the fuzzy full-scan that makes large
    # builds superlinear). None keeps the SelfGraph preset default.
    resolver: str | None = None
    # Extraction tier for insert.text when no per-call facts are supplied
    # ("llm" | "regex"). Reported in the run record (rule 5).
    extraction: str = "regex"
    # Model passed to SelfGraph when extraction == "llm" ("provider/model").
    llm_model: str = "openai/gpt-4o-mini"
    # Record raw SDK payloads under this dir when set (Gate 0 / tests).
    raw_log_dir: str | None = None


@dataclass
class RawCall:
    method: str
    args: dict[str, Any]
    result: Any
    error: str | None = None


_TRUNCATED_EDGES = object()
_BULK_NODE_LIMIT = 150_000
_BULK_EDGE_LIMIT = 200_000
# HydraDB 0.5.0 admission control rejects any query whose LIMIT exceeds 100_000
# rows ("query_result_limit rejected by admission control"). Bulk preloads above
# that limit made every HydraDB retrieval fail, so cap them for that backend.
_HYDRADB_RESULT_LIMIT = 100_000
_HYDRADB_PAGE_SIZE = 10_000
_FAST_CTX: ContextVar[_RetrievalFastCache | None] = ContextVar("casegraph_retrieval_fast_cache", default=None)
_HOOKS_INSTALLED = False


def _is_admission_rejection(exc: Exception) -> bool:
    """True for HydraDB admission-control refusals (row-count or cursor-buffer caps)."""
    return "admission control" in str(exc)


def _freeze_cache_key(val: Any) -> Any:
    """Recursively turn mappings and iterables into hashable cache keys."""
    if isinstance(val, dict):
        return tuple(sorted((k, _freeze_cache_key(v)) for k, v in val.items()))
    if isinstance(val, (list, tuple)):
        return tuple(_freeze_cache_key(v) for v in val)
    if isinstance(val, set):
        return tuple(sorted(_freeze_cache_key(v) for v in val))
    return val


def _edge_id_order_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """Match KuzuStore ORDER BY r.sid, r.revision, a.id, b.id, r.etype semantics."""
    props = row.get("props") or {}
    sid = props.get("id")
    rev = props.get("revision")
    return (
        sid is None,
        "" if sid is None else str(sid),
        rev is None,
        0 if rev is None else rev,
        row.get("from_id") or "",
        row.get("to_id") or "",
        row.get("type") or "",
    )


class _RetrievalFastCache:
    """Instance-scoped memoization for pure CPU work during GraphGateway.retrieve."""

    def __init__(self, graph: Any) -> None:
        self.graph = graph
        self.generation: int = 0
        self.stem_cache: dict[str, str] = {}
        self.token_list_cache: dict[str, list[str]] = {}
        self.code_words_cache: dict[str, str] = {}
        self.entity_doc_cache: dict[tuple[str, str], tuple[str, list[str]]] = {}
        self.chunk_texts_cache: dict[str, dict[str, list[tuple[str, str, str]]]] = {}
        # Per-document stem→count memo. Keyed by id(doc); the tuple keeps the doc
        # list alive so the id stays valid for the cache's lifetime.
        self.term_counts_cache: dict[int, tuple[dict[str, int], list[str]]] = {}
        # Decoded entity-page memo (seed scan re-pages every entity each query).
        self.list_entities_cache: dict[tuple[Any, ...], list[Any]] = {}

    def invalidate(self) -> None:
        self.generation += 1
        self.entity_doc_cache.clear()
        self.chunk_texts_cache.clear()
        self.term_counts_cache.clear()
        self.list_entities_cache.clear()


def _install_retrieval_hooks() -> None:
    """Install lightweight ContextVar-gated memoization hooks on selfgraph.retrieval once."""
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    orig_stem = _sg_retrieval.stem
    orig_token_list = _sg_retrieval._token_list
    orig_code_words = _sg_retrieval._code_words
    orig_entity_doc = _sg_retrieval._entity_doc
    orig_chunk_texts = _sg_retrieval._chunk_texts
    orig_term_counts = _sg_retrieval._term_counts
    orig_list_entities = _sg_ops.list_entities

    def _fast_stem(token: str) -> str:
        ctx = _FAST_CTX.get()
        if ctx is None:
            return orig_stem(token)
        cached = ctx.stem_cache.get(token)
        if cached is not None:
            return cached
        res = orig_stem(token)
        if len(ctx.stem_cache) < 200_000:
            ctx.stem_cache[token] = res
        return res

    def _fast_token_list(text: str) -> list[str]:
        ctx = _FAST_CTX.get()
        if ctx is None:
            return orig_token_list(text)
        cached = ctx.token_list_cache.get(text)
        if cached is not None:
            return cached
        res = orig_token_list(text)
        if len(ctx.token_list_cache) < 100_000:
            ctx.token_list_cache[text] = res
        return res

    def _fast_code_words(text: str) -> str:
        ctx = _FAST_CTX.get()
        if ctx is None:
            return orig_code_words(text)
        cached = ctx.code_words_cache.get(text)
        if cached is not None:
            return cached
        res = orig_code_words(text)
        if len(ctx.code_words_cache) < 100_000:
            ctx.code_words_cache[text] = res
        return res

    def _fast_entity_doc(entity: Any) -> tuple[str, list[str]]:
        ctx = _FAST_CTX.get()
        if ctx is None:
            return orig_entity_doc(entity)
        key = (getattr(entity, "namespace", ""), entity.id)
        cached = ctx.entity_doc_cache.get(key)
        if cached is not None:
            return cached
        res = orig_entity_doc(entity)
        ctx.entity_doc_cache[key] = res
        return res

    async def _fast_chunk_texts(graph: Any, ns: str, versions: list[str]) -> dict[str, list[tuple[str, str, str]]]:
        ctx = _FAST_CTX.get()
        if ctx is None or graph is not ctx.graph:
            return await orig_chunk_texts(graph, ns, versions)
        ns_cache = ctx.chunk_texts_cache.setdefault(ns, {})
        missing = [sv for sv in dict.fromkeys(versions) if sv not in ns_cache]
        if missing:
            fetched = await orig_chunk_texts(graph, ns, missing)
            for sv in missing:
                ns_cache[sv] = fetched.get(sv, [])
        return {sv: ns_cache[sv] for sv in versions if sv in ns_cache}

    def _fast_term_counts(query: set[str], doc: list[str]) -> dict[str, int]:
        ctx = _FAST_CTX.get()
        if ctx is None:
            return orig_term_counts(query, doc)
        cached = ctx.term_counts_cache.get(id(doc))
        if cached is None or cached[1] is not doc:
            counts: dict[str, int] = {}
            for token in doc:
                s = _fast_stem(token)
                counts[s] = counts.get(s, 0) + 1
            if len(ctx.term_counts_cache) < 200_000:
                ctx.term_counts_cache[id(doc)] = (counts, doc)
        else:
            counts = cached[0]
        if not query:
            return {}
        return {t: c for t, c in counts.items() if t in query}

    async def _fast_list_entities(
        runner: Any,
        ns: str,
        *,
        type: str | None,
        name: str | None,
        skip: int,
        limit: int,
        canonical: Any = None,
        after: str | None = None,
        placeholder: bool | None = None,
    ) -> list[Any]:
        ctx = _FAST_CTX.get()
        if ctx is None:
            return await orig_list_entities(
                runner, ns, type=type, name=name, skip=skip, limit=limit,
                canonical=canonical, after=after, placeholder=placeholder,
            )
        key = (id(runner), ns, type, name, skip, limit, after, placeholder,
               id(canonical) if canonical is not None else 0)
        cached = ctx.list_entities_cache.get(key)
        if cached is None:
            cached = await orig_list_entities(
                runner, ns, type=type, name=name, skip=skip, limit=limit,
                canonical=canonical, after=after, placeholder=placeholder,
            )
            if len(ctx.list_entities_cache) < 50_000:
                ctx.list_entities_cache[key] = cached
        return list(cached)

    _sg_retrieval.stem = _fast_stem
    _sg_retrieval._token_list = _fast_token_list
    _sg_retrieval._code_words = _fast_code_words
    _sg_retrieval._entity_doc = _fast_entity_doc
    _sg_retrieval._chunk_texts = _fast_chunk_texts
    _sg_retrieval._term_counts = _fast_term_counts
    _sg_ops.list_entities = _fast_list_entities
    _HOOKS_INSTALLED = True


class _CachedReadStore:
    """Read-through store proxy that caches graph reads and clears cleanly on any write."""

    def __init__(
        self,
        inner: Any,
        fast_cache: _RetrievalFastCache | None = None,
        *,
        bulk_node_limit: int = _BULK_NODE_LIMIT,
        bulk_edge_limit: int = _BULK_EDGE_LIMIT,
        bulk_page_size: int | None = None,
    ) -> None:
        self._inner = inner
        self._fast_cache = fast_cache
        self._bulk_node_limit = bulk_node_limit
        self._bulk_edge_limit = bulk_edge_limit
        # Page size for bulk preloads (None = one query). HydraDB caps each response
        # at 100k rows and a 64 MiB cursor buffer, so it preloads in keyset pages.
        self._bulk_page_size = bulk_page_size
        self._nodes_by_id: dict[tuple[str, str, str], dict[str, Any] | None] = {}
        self._full_nodes: dict[tuple[str, str], tuple[list[dict[str, Any]], list[str]]] = {}
        self._full_node_field_index: dict[tuple[str, str, str], dict[str, list[int]]] = {}
        self._full_nodes_overflow: set[tuple[str, str]] = set()
        self._node_queries: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        self._edges_by_endpoint: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._edge_bulk_complete: set[tuple[Any, ...]] = set()
        self._edge_bulk_overflow: set[tuple[Any, ...]] = set()
        self._edge_queries: dict[tuple[Any, ...], list[dict[str, Any]]] = {}

    def invalidate(self) -> None:
        self._nodes_by_id.clear()
        self._full_nodes.clear()
        self._full_node_field_index.clear()
        self._full_nodes_overflow.clear()
        self._node_queries.clear()
        self._edges_by_endpoint.clear()
        self._edge_bulk_complete.clear()
        self._edge_bulk_overflow.clear()
        self._edge_queries.clear()
        if self._fast_cache is not None:
            self._fast_cache.invalidate()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def _paged_nodes(self, ns: str, label: str) -> list[dict[str, Any]]:
        """Fetch up to the bulk limit, in keyset pages when the store caps response size."""
        if not self._bulk_page_size:
            return await self._inner.match_nodes(
                ns, label, order_by="id", skip=0, limit=self._bulk_node_limit
            )
        rows: list[dict[str, Any]] = []
        last: str | None = None
        while len(rows) < self._bulk_node_limit:
            page = await self._inner.match_nodes(
                ns, label, order_by="id", skip=0, limit=self._bulk_page_size, id_gt=last
            )
            rows.extend(page)
            if len(page) < self._bulk_page_size:
                break
            last = page[-1]["id"]
        return rows

    async def _paged_edges(self, ns: str, **kwargs: Any) -> list[dict[str, Any]]:
        if not self._bulk_page_size:
            return await self._inner.match_edges(
                ns, order_by="id", skip=0, limit=self._bulk_edge_limit, **kwargs
            )
        rows: list[dict[str, Any]] = []
        while len(rows) < self._bulk_edge_limit:
            page = await self._inner.match_edges(
                ns, order_by="id", skip=len(rows), limit=self._bulk_page_size, **kwargs
            )
            rows.extend(page)
            if len(page) < self._bulk_page_size:
                break
        return rows

    async def _ensure_full_nodes(
        self, ns: str, label: str
    ) -> tuple[list[dict[str, Any]], list[str]] | None:
        full = self._full_nodes.get((ns, label))
        if full is not None:
            return full
        if (ns, label) in self._full_nodes_overflow:
            return None
        try:
            all_rows = await self._paged_nodes(ns, label)
        except Exception as exc:
            if not _is_admission_rejection(exc):
                raise
            # HydraDB refused the bulk preload (result/cursor size limits): fall back
            # to the store's own paged queries for this label.
            self._full_nodes_overflow.add((ns, label))
            return None
        if len(all_rows) < self._bulk_node_limit:
            ids_index = [row["id"] for row in all_rows]
            full = (all_rows, ids_index)
            self._full_nodes[(ns, label)] = full
            for row in all_rows:
                self._nodes_by_id[(ns, label, row["id"])] = row
            return full
        self._full_nodes_overflow.add((ns, label))
        return None

    async def match_nodes(
        self,
        ns: str,
        label: str,
        *,
        equals: dict[str, Any] | None = None,
        any_of: dict[str, Any] | None = None,
        order_by: str = "id",
        skip: int = 0,
        limit: int = 1000,
        id_gt: str | None = None,
    ) -> list[dict[str, Any]]:
        if not equals and order_by == "id" and (ns, label) not in self._full_nodes_overflow:
            should_preload = (any_of is None and skip == 0 and limit >= 50) or (
                any_of is not None
                and len(any_of) == 1
                and label in ("Evidence", "SourceVersion", "Chunk", "Entity", "DecisionStep")
            )
            if should_preload or (ns, label) in self._full_nodes:
                full = await self._ensure_full_nodes(ns, label)
                if full is not None:
                    all_rows, ids_index = full
                    if any_of is None:
                        start = bisect_right(ids_index, id_gt) if id_gt is not None else 0
                        return all_rows[start + skip : start + skip + limit]
                    if len(any_of) == 1:
                        field_name, raw_vals = next(iter(any_of.items()))
                        if not raw_vals:
                            return []
                        if all(isinstance(v, str) for v in raw_vals):
                            if field_name == "id":
                                unique_vals = sorted(dict.fromkeys(raw_vals))
                                if id_gt is not None:
                                    unique_vals = [v for v in unique_vals if v > id_gt]
                                matched = [
                                    self._nodes_by_id[(ns, label, nid)]
                                    for nid in unique_vals
                                    if self._nodes_by_id.get((ns, label, nid)) is not None
                                ]
                                return matched[skip : skip + limit]  # type: ignore[return-value]
                            idx_key = (ns, label, field_name)
                            field_index = self._full_node_field_index.get(idx_key)
                            if field_index is None:
                                field_index = {}
                                for pos, row in enumerate(all_rows):
                                    rv = row.get(field_name)
                                    if isinstance(rv, str):
                                        field_index.setdefault(rv, []).append(pos)
                                self._full_node_field_index[idx_key] = field_index
                            positions: list[int] = []
                            for val in dict.fromkeys(raw_vals):
                                positions.extend(field_index.get(val, ()))
                            positions.sort()
                            if id_gt is not None:
                                positions = [p for p in positions if ids_index[p] > id_gt]
                            return [all_rows[p] for p in positions[skip : skip + limit]]

        if (
            any_of is not None
            and len(any_of) == 1
            and "id" in any_of
            and not equals
            and order_by == "id"
            and skip == 0
            and id_gt is None
        ):
            raw_ids = list(dict.fromkeys(any_of["id"]))
            if not raw_ids:
                return []
            if (ns, label) in self._full_nodes:
                return [
                    self._nodes_by_id[(ns, label, nid)]
                    for nid in sorted(raw_ids)
                    if self._nodes_by_id.get((ns, label, nid)) is not None
                ][:limit]  # type: ignore[return-value]
            missing = [nid for nid in raw_ids if (ns, label, nid) not in self._nodes_by_id]
            if missing:
                fetched = await self._inner.match_nodes(
                    ns,
                    label,
                    any_of={"id": missing},
                    order_by="id",
                    skip=0,
                    limit=max(len(missing), limit),
                )
                found_ids = set()
                for row in fetched:
                    nid = row["id"]
                    found_ids.add(nid)
                    self._nodes_by_id[(ns, label, nid)] = row
                for nid in missing:
                    if nid not in found_ids:
                        self._nodes_by_id[(ns, label, nid)] = None
            out = [
                self._nodes_by_id[(ns, label, nid)]
                for nid in sorted(raw_ids)
                if self._nodes_by_id.get((ns, label, nid)) is not None
            ]
            return out[:limit]  # type: ignore[return-value]

        key = (
            ns,
            label,
            _freeze_cache_key(equals),
            _freeze_cache_key(any_of),
            order_by,
            skip,
            limit,
            id_gt,
        )
        cached = self._node_queries.get(key)
        if cached is not None:
            return cached
        rows = await self._inner.match_nodes(
            ns,
            label,
            equals=equals,
            any_of=any_of,
            order_by=order_by,
            skip=skip,
            limit=limit,
            id_gt=id_gt,
        )
        self._node_queries[key] = rows
        return rows

    async def _exact_match_edges(
        self,
        ns: str,
        *,
        from_label: str,
        to_label: str | None = None,
        type: str | None = None,
        from_id: str | None = None,
        to_id: str | None = None,
        from_in: list[str] | None = None,
        to_in: list[str] | None = None,
        current_only: bool = False,
        equals: dict[str, Any] | None = None,
        order_by: str = "id",
        skip: int = 0,
        limit: int = 1000,
        id_gt: str | None = None,
    ) -> list[dict[str, Any]]:
        key = (
            ns,
            from_label,
            to_label,
            type,
            from_id,
            to_id,
            _freeze_cache_key(from_in),
            _freeze_cache_key(to_in),
            current_only,
            _freeze_cache_key(equals),
            order_by,
            skip,
            limit,
            id_gt,
        )
        cached = self._edge_queries.get(key)
        if cached is not None:
            return cached
        rows = await self._inner.match_edges(
            ns,
            from_label=from_label,
            to_label=to_label,
            type=type,
            from_id=from_id,
            to_id=to_id,
            from_in=from_in,
            to_in=to_in,
            current_only=current_only,
            equals=equals,
            order_by=order_by,
            skip=skip,
            limit=limit,
            id_gt=id_gt,
        )
        self._edge_queries[key] = rows
        return rows

    async def match_edges(
        self,
        ns: str,
        *,
        from_label: str,
        to_label: str | None = None,
        type: str | None = None,
        from_id: str | None = None,
        to_id: str | None = None,
        from_in: list[str] | None = None,
        to_in: list[str] | None = None,
        current_only: bool = False,
        equals: dict[str, Any] | None = None,
        order_by: str = "id",
        skip: int = 0,
        limit: int = 1000,
        id_gt: str | None = None,
    ) -> list[dict[str, Any]]:
        if (
            (from_in is not None) ^ (to_in is not None)
            and from_id is None
            and to_id is None
            and not equals
            and order_by == "id"
            and id_gt is None
        ):
            side = "from_in" if from_in is not None else "to_in"
            row_key = "from_id" if side == "from_in" else "to_id"
            ids = list(dict.fromkeys(from_in if side == "from_in" else to_in))
            if not ids:
                return []
            scope = (ns, from_label, to_label, type, current_only, side)
            bulk_key = (ns, from_label, to_label, type, current_only)
            ep_map = self._edges_by_endpoint.setdefault(scope, {})
            if bulk_key not in self._edge_bulk_complete and bulk_key not in self._edge_bulk_overflow:
                try:
                    all_edges = await self._paged_edges(
                        ns,
                        from_label=from_label,
                        to_label=to_label,
                        type=type,
                        current_only=current_only,
                    )
                except Exception as exc:
                    if not _is_admission_rejection(exc):
                        raise
                    all_edges = None
                if all_edges is not None and len(all_edges) < self._bulk_edge_limit:
                    out_map = self._edges_by_endpoint.setdefault((*bulk_key, "from_in"), {})
                    in_map = self._edges_by_endpoint.setdefault((*bulk_key, "to_in"), {})
                    for row in all_edges:
                        out_map.setdefault(row["from_id"], []).append(row)
                        in_map.setdefault(row["to_id"], []).append(row)
                    self._edge_bulk_complete.add(bulk_key)
                else:
                    self._edge_bulk_overflow.add(bulk_key)
            if bulk_key in self._edge_bulk_complete:
                combined = [row for eid in ids for row in ep_map.get(eid, ())]
                combined.sort(key=_edge_id_order_key)
                return combined[skip : skip + limit]
            if skip == 0 and not any(ep_map.get(eid) is _TRUNCATED_EDGES for eid in ids):
                missing = [eid for eid in ids if eid not in ep_map]
                if missing:
                    fetched = await self._inner.match_edges(
                        ns,
                        from_label=from_label,
                        to_label=to_label,
                        type=type,
                        current_only=current_only,
                        order_by="id",
                        skip=0,
                        limit=limit,
                        **{side: missing},
                    )
                    if len(fetched) >= limit:
                        if len(missing) == 1:
                            ep_map[missing[0]] = _TRUNCATED_EDGES
                        return await self._exact_match_edges(
                            ns,
                            from_label=from_label,
                            to_label=to_label,
                            type=type,
                            from_id=from_id,
                            to_id=to_id,
                            from_in=from_in,
                            to_in=to_in,
                            current_only=current_only,
                            equals=equals,
                            order_by=order_by,
                            skip=skip,
                            limit=limit,
                            id_gt=id_gt,
                        )
                    grouped: dict[str, list[dict[str, Any]]] = {eid: [] for eid in missing}
                    for row in fetched:
                        grouped[row[row_key]].append(row)
                    ep_map.update(grouped)
                combined = [row for eid in ids for row in ep_map[eid]]
                if len(combined) < limit:
                    combined.sort(key=_edge_id_order_key)
                    return combined
        return await self._exact_match_edges(
            ns,
            from_label=from_label,
            to_label=to_label,
            type=type,
            from_id=from_id,
            to_id=to_id,
            from_in=from_in,
            to_in=to_in,
            current_only=current_only,
            equals=equals,
            order_by=order_by,
            skip=skip,
            limit=limit,
            id_gt=id_gt,
        )

    async def upsert_node(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.upsert_node(*args, **kwargs)

    async def upsert_nodes(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.upsert_nodes(*args, **kwargs)

    async def delete_node(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.delete_node(*args, **kwargs)

    async def delete_nodes(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.delete_nodes(*args, **kwargs)

    async def delete_nodes_by(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.delete_nodes_by(*args, **kwargs)

    async def create_edge(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.create_edge(*args, **kwargs)

    async def create_edges(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.create_edges(*args, **kwargs)

    async def update_current_edge(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.update_current_edge(*args, **kwargs)

    async def delete_edges(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.delete_edges(*args, **kwargs)

    async def delete_edges_touching_by_type(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.delete_edges_touching_by_type(*args, **kwargs)

    async def run_cypher(self, *args: Any, **kwargs: Any) -> Any:
        self.invalidate()
        return await self._inner.run_cypher(*args, **kwargs)


@dataclass
class GraphGateway:
    """Thin async façade over SelfGraph."""

    config: GatewayConfig
    _graph: Any = field(default=None, repr=False)
    _raw: list[RawCall] = field(default_factory=list, repr=False)
    _fast_cache: _RetrievalFastCache | None = field(default=None, repr=False)
    _cached_store: _CachedReadStore | None = field(default=None, repr=False)
    _retrieve_lock: asyncio.Lock | None = field(default=None, repr=False)

    @classmethod
    def from_eval_yaml(
        cls,
        path: str | Path = "eval.yaml",
        *,
        extraction_override: str | None = None,
        kuzu_path_override: str | None = None,
        kuzu_buffer_mb_override: int | None = None,
    ) -> GraphGateway:
        import yaml

        data = yaml.safe_load(Path(path).read_text())
        store = data.get("store") or {}
        token = store.get("auth_token") or os.environ.get(store.get("auth_env", "HYDRADB_TOKEN"))
        if not token:
            token = "local-development-token-32-bytes"
        # Dev may force the embedded KuzuStore (e.g. CASEGRAPH_BACKEND=kuzu) without
        # editing the frozen config; HydraDB remains the reported backend.
        backend = os.environ.get("CASEGRAPH_BACKEND") or store.get("backend", "hydradb")
        ext_mode = (
            extraction_override
            or data.get("extraction_mode")
            or store.get("extraction")
            or (data.get("extraction") or {}).get("mode")
        )
        if ext_mode not in VALID_EXTRACTION_MODES:
            raise ValueError(
                f"Explicit extraction mode must be one of {sorted(VALID_EXTRACTION_MODES)}; got {ext_mode!r}"
            )
        raw_model = (data.get("extraction") or {}).get("model", "gpt-4o-mini")
        llm_model = raw_model if "/" in str(raw_model) else f"openai/{raw_model}"
        return cls(
            GatewayConfig(
                backend=backend,
                uri=store.get("uri", "bolt://127.0.0.1:7687"),
                auth_token=token,
                namespace=store.get("namespace", "casegraph"),
                kuzu_path=kuzu_path_override or store.get("kuzu_path", "data/graphs/dev.kuzu"),
                kuzu_buffer_mb=(
                    kuzu_buffer_mb_override
                    if kuzu_buffer_mb_override is not None
                    else store.get("kuzu_buffer_mb", 512)
                ),
                resolver=store.get("resolver"),
                extraction=ext_mode,
                llm_model=llm_model,
            )
        )

    def _make_store(self) -> Any:
        if self.config.backend == "hydradb":
            token = self.config.auth_token or "local-development-token-32-bytes"
            return HydraDBStore(self.config.uri, auth=("neo4j", token))
        path = Path(self.config.kuzu_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return KuzuStore(str(path), buffer_pool_size=self.config.kuzu_buffer_mb << 20)

    async def __aenter__(self) -> Self:
        kwargs: dict[str, Any] = {
            "namespace": self.config.namespace,
            "extraction": self.config.extraction,  # reported in the run record (rule 5)
            "resolver": self.config.resolver,
        }
        if self.config.extraction == "llm":
            kwargs["llm"] = self.config.llm_model
            kwargs["llm_tasks"] = {
                "preferences": {"enabled": False},
                "decisions": {"enabled": False},
            }
        _install_retrieval_hooks()
        raw_store = self._make_store()
        fast_cache = _RetrievalFastCache(None)
        if self.config.backend == "hydradb":
            cached_store = _CachedReadStore(
                raw_store,
                fast_cache=fast_cache,
                bulk_node_limit=_BULK_NODE_LIMIT,
                bulk_edge_limit=_BULK_EDGE_LIMIT,
                bulk_page_size=_HYDRADB_PAGE_SIZE,
            )
        else:
            cached_store = _CachedReadStore(raw_store, fast_cache=fast_cache)
        self._graph = SelfGraph(cached_store, **kwargs)
        fast_cache.graph = self._graph
        self._fast_cache = fast_cache
        self._cached_store = cached_store
        await self._graph.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._graph is not None:
            await self._graph.__aexit__(*exc)
            self._graph = None
        if self._cached_store is not None:
            self._cached_store.invalidate()
            self._cached_store = None
        self._fast_cache = None

    def invalidate_read_cache(self) -> None:
        """Clear cached read state (called automatically after writes)."""
        if self._cached_store is not None:
            self._cached_store.invalidate()
        elif self._fast_cache is not None:
            self._fast_cache.invalidate()

    @property
    def graph(self) -> Any:
        if self._graph is None:
            raise RuntimeError("GraphGateway is not open; use 'async with GraphGateway(...)'")
        return self._graph

    def entity_id(self, type_name: str, name: str) -> str:
        """Deterministic SelfGraph entity id (corporate suffixes stripped for orgs)."""
        return sg_entity_id(type_name, name)

    @property
    def backend(self) -> str:
        return self.config.backend

    @property
    def graph_description(self) -> str:
        """Human-readable location of the graph this gateway reads."""
        if self.config.backend == "hydradb":
            return f"{self.config.uri} (ns={self.config.namespace})"
        return str(self.config.kuzu_path)

    async def list_source_ids(self) -> list[str]:
        """Source ids recorded in the namespace (read-only; for safety checks only)."""
        import selfgraph._ops as sg_ops

        reader = await self.graph._reader()
        return await sg_ops.source_ids(reader, self.config.namespace)

    async def verify_sources(
        self, source_map: dict[str, str], *, strict: bool = True
    ) -> dict[str, list[str]]:
        """Assert every CaseGraph version in ``source_map`` exists in the graph.

        ``build_graph`` writes ``source_id = version_id``, so the graph's source
        ids are exactly the map's values. A mismatch means the graph was built on
        a different backend (e.g. Kuzu) or from a different corpus than the map
        describes, and retrieval would silently return nothing — fail loudly.
        """
        present = set(await self.list_source_ids())
        expected = set(source_map.values())
        missing = sorted(expected - present)
        extra = sorted(present - expected)
        if strict and missing:
            example = ", ".join(missing[:3])
            raise GraphSourceError(
                f"graph backend={self.backend} [{self.graph_description}] is missing "
                f"{len(missing)}/{len(expected)} expected sources (e.g. {example}). "
                "Rebuild the graph on this backend (`make build-graph`), or set "
                "CASEGRAPH_BACKEND=kuzu to match the graph that was built."
            )
        return {"missing": missing, "extra": extra}

    def _record(self, method: str, args: dict[str, Any], result: Any, error: str | None = None) -> None:
        call = RawCall(method=method, args=args, result=_to_plain(result), error=error)
        self._raw.append(call)
        if self.config.raw_log_dir:
            out = Path(self.config.raw_log_dir)
            out.mkdir(parents=True, exist_ok=True)
            path = out / f"{len(self._raw):04d}_{method}.json"
            path.write_text(json.dumps({"method": method, "args": args, "result": call.result, "error": error}, indent=2, default=str))

    @property
    def raw_calls(self) -> list[RawCall]:
        return list(self._raw)

    async def insert_text(
        self,
        text: str,
        *,
        source_id: str,
        metadata: dict[str, Any] | None = None,
        event_time: datetime | str | None = None,
        facts: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Insert source text; optional structured facts skip extraction."""
        if self.config.extraction == "llm" and facts is None:
            require_api_key("GraphGateway.insert_text (extraction=llm)", model=self.config.llm_model)
        args = {
            "source_id": source_id,
            "metadata": metadata,
            "event_time": event_time,
            "has_facts": facts is not None,
            **{k: v for k, v in kwargs.items() if k != "facts"},
        }
        try:
            self.invalidate_read_cache()
            result = await self.graph.insert.text(
                text,
                source_id=source_id,
                metadata=metadata,
                event_time=event_time,
                facts=facts,
                **kwargs,
            )
            self._record("insert.text", args, result)
            return result
        except Exception as exc:
            self._record("insert.text", args, None, error=f"{type(exc).__name__}: {exc}")
            raise

    async def insert_facts(
        self,
        facts: dict[str, Any],
        *,
        source_id: str | None = None,
        event_time: datetime | str | None = None,
        **kwargs: Any,
    ) -> Any:
        args = {"source_id": source_id, "event_time": event_time, "relation_count": len(facts.get("relations") or [])}
        try:
            self.invalidate_read_cache()
            result = await self.graph.insert.facts(facts, source_id=source_id, event_time=event_time, **kwargs)
            self._record("insert.facts", args, result)
            return result
        except Exception as exc:
            self._record("insert.facts", args, None, error=f"{type(exc).__name__}: {exc}")
            raise

    async def retrieve(
        self,
        query: str | None = None,
        *,
        entity_ids: list[str] | None = None,
        depth: int = 2,
        k: int = 20,
        max_nodes: int = 200,
        budget_tokens: int = 4000,
        as_of: datetime | str | None = None,
        known_at: datetime | str | None = None,
        numbered: bool = True,
        strategy: str | None = "bfs",
        **kwargs: Any,
    ) -> Any:
        args = {
            "query": query,
            "entity_ids": entity_ids,
            "depth": depth,
            "k": k,
            "max_nodes": max_nodes,
            "budget_tokens": budget_tokens,
            "as_of": as_of,
            "known_at": known_at,
            "strategy": strategy,
        }
        if self._retrieve_lock is None:
            self._retrieve_lock = asyncio.Lock()
        # One traversal at a time: the shared read cache fills itself with bulk scans, and
        # concurrent cold fills exceed HydraDB's 30 s query timeout. Callers may still run
        # LLM work concurrently around this.
        async with self._retrieve_lock:
            return await self._retrieve_locked(query, args, entity_ids=entity_ids, depth=depth, k=k,
                                               max_nodes=max_nodes, budget_tokens=budget_tokens,
                                               as_of=as_of, known_at=known_at, numbered=numbered,
                                               strategy=strategy, **kwargs)

    async def _retrieve_locked(self, query: str | None, args: dict[str, Any], *, entity_ids: Any,
                               depth: int, k: int, max_nodes: int, budget_tokens: int, as_of: Any,
                               known_at: Any, numbered: bool, strategy: str | None,
                               **kwargs: Any) -> Any:
        try:
            token = _FAST_CTX.set(self._fast_cache) if self._fast_cache is not None else None
            try:
                result = await self.graph.retrieve(
                    query,
                    entity_ids=entity_ids,
                    depth=depth,
                    k=k,
                    max_nodes=max_nodes,
                    budget_tokens=budget_tokens,
                    as_of=as_of,
                    known_at=known_at,
                    numbered=numbered,
                    strategy=strategy,
                    **kwargs,
                )
            finally:
                if token is not None:
                    _FAST_CTX.reset(token)
            self._record("retrieve", args, result)
            return result
        except Exception as exc:
            self._record("retrieve", args, None, error=f"{type(exc).__name__}: {exc}")
            raise

    async def search_passages(self, query: str, *, k: int = 20, **kwargs: Any) -> Any:
        result = await self.graph.search(query, kinds=["passage"], k=k, **kwargs)
        self._record("search", {"query": query, "k": k, "kinds": ["passage"]}, result)
        return result

    async def check_answerable(self, question: str, **kwargs: Any) -> Any:
        result = await self.graph.check_answerable(question, **kwargs)
        self._record("check_answerable", {"question": question, **kwargs}, result)
        return result

    async def diff(
        self,
        since: datetime | str,
        until: datetime | str | None = None,
        *,
        entity: str | None = None,
    ) -> Any:
        result = await self.graph.diff(since, until, entity=entity)
        self._record("diff", {"since": since, "until": until, "entity": entity}, result)
        return result

    async def relation_evidence(self, relation_id: str) -> Any:
        result = await self.graph.relations.evidence(relation_id)
        self._record("relations.evidence", {"id": relation_id}, result)
        return result

    async def certify(self, relation_id: str, *, by: str) -> Any:
        self.invalidate_read_cache()
        result = await self.graph.relations.certify(relation_id, by=by)
        self._record("relations.certify", {"id": relation_id, "by": by}, result)
        return result

    async def readiness(self) -> Any:
        result = await self.graph.readiness()
        self._record("readiness", {}, result)
        return result


def open_sync(config: GatewayConfig | None = None) -> SyncSelfGraph:
    """Sync helper for scripts; prefer GraphGateway in app/eval code."""
    cfg = config or GatewayConfig()
    if cfg.backend == "hydradb":
        token = cfg.auth_token or os.environ.get("HYDRADB_TOKEN") or "local-development-token-32-bytes"
        store = HydraDBStore(cfg.uri, auth=("neo4j", token))
    else:
        Path(cfg.kuzu_path).parent.mkdir(parents=True, exist_ok=True)
        store = KuzuStore(cfg.kuzu_path, buffer_pool_size=128 << 20)
    return SyncSelfGraph(store, namespace=cfg.namespace, extraction="regex")


def _to_plain(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    if hasattr(obj, "model_dump"):
        return _to_plain(obj.model_dump())
    return repr(obj)


def main_gate0_check() -> None:
    """CLI sanity: connect and print readiness."""
    import asyncio

    async def _run() -> None:
        async with GraphGateway.from_eval_yaml() as gw:
            r = await gw.readiness()
            print(json.dumps(_to_plain(r), indent=2, default=str))

    asyncio.run(_run())
