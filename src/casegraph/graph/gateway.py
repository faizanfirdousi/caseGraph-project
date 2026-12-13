"""GraphGateway — the only module that imports selfgraph.

Wraps reads/writes, records raw responses for tests, and isolates Gate 0 surprises.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self

# selfgraph is imported only here (and in scripts/gate0_probe.py for platform probes).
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


@dataclass
class GraphGateway:
    """Thin async façade over SelfGraph."""

    config: GatewayConfig
    _graph: Any = field(default=None, repr=False)
    _raw: list[RawCall] = field(default_factory=list, repr=False)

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
        self._graph = SelfGraph(self._make_store(), **kwargs)
        await self._graph.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._graph is not None:
            await self._graph.__aexit__(*exc)
            self._graph = None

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
