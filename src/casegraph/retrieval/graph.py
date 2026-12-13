"""System D — graph retrieval via GraphGateway (§7.1).

Seeds come from SelfGraph's own BM25 matching; traversal is BFS to depth k; the
returned passages are mapped back to CaseGraph documents by source version id,
with an exact-text fallback (Gate 0 §3.1: SelfGraph passage ids are not
guaranteed to be CaseGraph document ids).
"""

from __future__ import annotations

from typing import Any

from casegraph.retrieval.protocol import PassageCandidate, PassageRecord, RetrievalRequest


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class GraphRetriever:
    system_id = "D"

    def __init__(
        self,
        gateway: Any,
        records: list[PassageRecord],
        *,
        source_map: dict[str, str] | None = None,
        depth: int = 2,
        k: int = 20,
        budget_tokens: int = 4000,
    ) -> None:
        self.gateway = gateway
        self.by_version = {r.version_id: r for r in records}
        self.by_source_version = {
            source_version: self.by_version[version_id]
            for source_version, version_id in (source_map or {}).items()
            if version_id in self.by_version
        }
        self.by_text = {r.text: r for r in records}
        self.depth = depth
        self.k = k
        self.budget_tokens = budget_tokens

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        result = await self.gateway.retrieve(
            request.query,
            depth=self.depth,
            k=self.k,
            budget_tokens=self.budget_tokens,
            as_of=request.as_of,
            known_at=request.known_at,
        )
        out: list[PassageCandidate] = []
        seen: set[str] = set()
        for rank, ev in enumerate(_evidence(result), start=1):
            rec = self._resolve(ev)
            if rec is None or rec.passage_id in seen:
                continue
            seen.add(rec.passage_id)
            score = _get(ev, "score")
            out.append(
                PassageCandidate(
                    document_id=rec.document_id,
                    version_id=rec.version_id,
                    passage_id=rec.passage_id,
                    text=_get(ev, "text") or rec.text,
                    score=float(score) if score is not None else 1.0 / rank,
                    publisher=rec.publisher,
                    published_at=rec.published_at,
                    hop=_get(ev, "hop"),
                    path=tuple(_get(ev, "path") or ()),
                    system=self.system_id,
                )
            )
        return out[: request.top_k]

    def _resolve(self, ev: Any) -> PassageRecord | None:
        for key in ("source_id", "source_version", "version_id", "id"):
            value = _get(ev, key)
            if not value:
                continue
            if value in self.by_version:
                return self.by_version[value]
            if value in self.by_source_version:
                return self.by_source_version[value]
            # Evidence ids look like "sv:<hash>:chunk:<n>"; keep the source-version part.
            base = value.split(":chunk:", 1)[0]
            if base in self.by_source_version:
                return self.by_source_version[base]
        text = _get(ev, "text")
        if text and text in self.by_text:
            return self.by_text[text]
        return None


def _evidence(result: Any) -> list[Any]:
    evidence = _get(result, "evidence") or []
    return [e for e in evidence if _get(e, "kind") in (None, "passage")]
