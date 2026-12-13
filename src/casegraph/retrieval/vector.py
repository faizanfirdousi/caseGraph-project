"""System B — one frozen embedding model over the shared chunks (§8.1).

Mock-first: with no provider key configured, a deterministic hashing embedder is
used so the harness runs end to end offline. With a key, the configured embedding
model is used and every vector is cached on disk (§4.4, §8.2).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from typing import Any, Protocol, runtime_checkable

import numpy as np

from casegraph.config import require_api_key
from casegraph.retrieval.bm25 import candidate_from_record
from casegraph.retrieval.protocol import PassageCandidate, PassageRecord, RetrievalRequest
from casegraph.storage.cache import DiskCache, cache_key

_TOKEN = re.compile(r"[a-z0-9]+")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")


@runtime_checkable
class Embedder(Protocol):
    name: str

    def encode(self, texts: list[str]) -> np.ndarray:
        """Return an (n, d) float32 matrix with L2-normalized rows."""
        ...


def _l2_normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


class HashingEmbedder:
    """Deterministic bag-of-words hashing embedding (offline fallback)."""

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.name = f"hashing-{dim}"

    def encode(self, texts: list[str]) -> np.ndarray:
        matrix = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            for token in _TOKEN.findall(text.lower()):
                digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
                matrix[i, int.from_bytes(digest, "big") % self.dim] += 1.0
        return _l2_normalize(matrix)


class LitellmEmbedder:
    """Provider embeddings via litellm, cached per text on disk."""

    def __init__(self, model: str, cache: DiskCache, *, batch_size: int = 256) -> None:
        self.model = model
        self.cache = cache
        self.batch_size = batch_size
        self.name = model

    def _cached(self, text: str) -> np.ndarray | None:
        got = self.cache.get(cache_key("embed", self.model, text))
        return None if got is None else np.asarray(got, dtype=np.float32)

    def encode(self, texts: list[str]) -> np.ndarray:
        import litellm

        vectors: list[np.ndarray | None] = [self._cached(t) for t in texts]
        missing = [i for i, v in enumerate(vectors) if v is None]
        if missing:
            require_api_key(f"LitellmEmbedder ({self.model})", model=self.model)
        for start in range(0, len(missing), self.batch_size):
            batch = missing[start : start + self.batch_size]
            response = litellm.embedding(model=self.model, input=[texts[i] for i in batch])
            for pos, item in zip(batch, response.data):
                raw: Any = item["embedding"] if isinstance(item, dict) else item.embedding
                vec = np.asarray(raw, dtype=np.float32)
                vectors[pos] = vec
                self.cache.set(cache_key("embed", self.model, texts[pos]), vec.tolist(), model=self.model)
        matrix = np.vstack([v for v in vectors if v is not None]).astype(np.float32)
        return _l2_normalize(matrix)


def make_embedder(cache: DiskCache, *, embedder: str) -> Embedder:
    """Instantiate the explicitly configured embedder without silent fallback (G1)."""
    if embedder == "hashing" or embedder.startswith("hashing-"):
        return HashingEmbedder()
    require_api_key(f"Embedder ({embedder})", model=embedder)
    return LitellmEmbedder(embedder, cache)


def default_embedder(cache: DiskCache, *, model: str = "text-embedding-3-small") -> Embedder:
    return make_embedder(cache, embedder=model)


def _ranks(scores: np.ndarray, top_k: int) -> list[int]:
    order = np.argsort(-scores, kind="stable")
    return [int(i) for i in order[:top_k]]


class VectorRetriever:
    system_id = "B"

    def __init__(self, records: list[PassageRecord], embedder: Embedder) -> None:
        self.records = list(records)
        self.embedder = embedder
        if self.records:
            self.matrix = embedder.encode([r.text for r in self.records])
        else:
            self.matrix = np.zeros((0, 1), dtype=np.float32)

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        if not self.records:
            return []
        query_vec = self.embedder.encode([request.query])[0]
        sims = self.matrix @ query_vec
        out: list[PassageCandidate] = []
        for i in _ranks(sims, request.top_k):
            if sims[i] <= 0:
                continue
            out.append(candidate_from_record(self.records[i], float(sims[i]), self.system_id))
        return out


def _published_satisfies(published_at: str | None, constraint: str | None) -> bool:
    if not constraint or not published_at:
        return True
    field, _, value = constraint.partition(":")
    if field == "before":
        return published_at[: len(value)] < value
    if field == "after":
        return published_at[: len(value)] > value
    return True


def parse_metadata_constraints(query: str, publishers: Iterable[str]) -> tuple[str | None, str | None]:
    """Rule-based publisher and date cues (§7.3). Returns (publisher, date_constraint)."""
    lower = query.lower()
    publisher = next((p for p in publishers if p and p.lower() in lower), None)

    date_constraint = None
    year = _YEAR.search(query)
    if year:
        token = year.group(0)
        if re.search(rf"\b(before|prior to|earlier than)\b[^.]*{token}", query, re.IGNORECASE):
            date_constraint = f"before:{token}"
        elif re.search(rf"\b(after|later than|since)\b[^.]*{token}", query, re.IGNORECASE):
            date_constraint = f"after:{token}"
    return publisher, date_constraint


class MetadataVectorRetriever(VectorRetriever):
    """System C — vector plus publisher/date constraints parsed by rules (§8.1)."""

    system_id = "C"

    def __init__(self, records: list[PassageRecord], embedder: Embedder, *, publishers: Iterable[str]) -> None:
        super().__init__(records, embedder)
        self.publishers = sorted({p for p in publishers if p})

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        if not self.records:
            return []
        publisher, date_constraint = parse_metadata_constraints(request.query, self.publishers)
        indices = list(range(len(self.records)))
        if publisher or date_constraint:
            filtered = [
                i
                for i, r in enumerate(self.records)
                if (not publisher or r.publisher == publisher)
                and _published_satisfies(r.published_at, date_constraint)
            ]
            # Degrade, don't drop: keep the unfiltered set if the constraint matches nothing.
            if filtered:
                indices = filtered
        query_vec = self.embedder.encode([request.query])[0]
        sims = self.matrix[indices] @ query_vec
        out: list[PassageCandidate] = []
        for j in _ranks(sims, request.top_k):
            if sims[j] <= 0:
                continue
            out.append(candidate_from_record(self.records[indices[j]], float(sims[j]), self.system_id))
        return out
