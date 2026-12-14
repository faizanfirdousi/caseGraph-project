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

    def __init__(
        self,
        model: str,
        cache: DiskCache,
        *,
        batch_size: int = 256,
        tokens_per_minute: int | None = None,
        call_kwargs: dict[str, Any] | None = None,
    ) -> None:
        self.model = model
        # Provider-specific call options (e.g. aws_region_name for Bedrock embeddings).
        self.call_kwargs = dict(call_kwargs or {})
        self.cache = cache
        self.batch_size = batch_size
        self.name = model
        # Free-tier providers cap tokens/minute (Gemini free: 30k). When set, batches are
        # sized under the cap and paced; this changes request timing, never the vectors.
        self.tokens_per_minute = tokens_per_minute
        self._sent: list[tuple[float, int]] = []

    def _batches(self, missing: list[int], texts: list[str]) -> list[list[int]]:
        cap = int(self.tokens_per_minute * 0.8) if self.tokens_per_minute else None
        out: list[list[int]] = []
        cur: list[int] = []
        cur_tok = 0
        for i in missing:
            tok = len(texts[i]) // 3 + 1  # conservative chars->tokens estimate
            if cur and (len(cur) >= self.batch_size or (cap is not None and cur_tok + tok > cap)):
                out.append(cur)
                cur, cur_tok = [], 0
            cur.append(i)
            cur_tok += tok
        if cur:
            out.append(cur)
        return out

    def _pace(self, tokens: int) -> None:
        if not self.tokens_per_minute:
            return
        import time

        while True:
            now = time.monotonic()
            self._sent = [(t, n) for t, n in self._sent if now - t < 60]
            if sum(n for _, n in self._sent) + tokens <= self.tokens_per_minute * 0.8 or not self._sent:
                self._sent.append((now, tokens))
                return
            time.sleep(max(1.0, 60 - (now - self._sent[0][0]) + 0.5))

    def _embed_with_retry(self, inputs: list[str]) -> Any:
        import re
        import sys
        import time

        import litellm

        for attempt in range(40):
            try:
                return litellm.embedding(
                    model=self.model, input=inputs, timeout=120, **self.call_kwargs
                )
            except (
                litellm.Timeout,
                litellm.APIConnectionError,
                litellm.ServiceUnavailableError,
                litellm.InternalServerError,
            ) as exc:
                if attempt == 39:
                    raise
                print(f"  embed transient error ({type(exc).__name__}); retrying in 10s", file=sys.stderr, flush=True)
                time.sleep(10)
                continue
            except litellm.RateLimitError as exc:
                if "per day" in str(exc).lower() or attempt == 39:
                    raise
                m = re.search(r"retry in ([0-9.]+)s", str(exc))
                wait = float(m.group(1)) + 2 if m else 30.0
                print(f"  embed rate-limited; sleeping {wait:.0f}s", file=sys.stderr, flush=True)
                time.sleep(wait)
        raise RuntimeError("unreachable")

    def _cached(self, text: str) -> np.ndarray | None:
        got = self.cache.get(cache_key("embed", self.model, text))
        return None if got is None else np.asarray(got, dtype=np.float32)

    def encode(self, texts: list[str]) -> np.ndarray:
        import sys

        vectors: list[np.ndarray | None] = [self._cached(t) for t in texts]
        missing = [i for i, v in enumerate(vectors) if v is None]
        if missing:
            require_api_key(f"LitellmEmbedder ({self.model})", model=self.model)
        batches = self._batches(missing, texts)
        for n, batch in enumerate(batches, 1):
            self._pace(sum(len(texts[i]) // 3 + 1 for i in batch))
            response = self._embed_with_retry([texts[i] for i in batch])
            if len(batches) > 5 and (n % 10 == 0 or n == len(batches)):
                print(f"  embedded batch {n}/{len(batches)}", file=sys.stderr, flush=True)
            for pos, item in zip(batch, response.data):
                raw: Any = item["embedding"] if isinstance(item, dict) else item.embedding
                vec = np.asarray(raw, dtype=np.float32)
                vectors[pos] = vec
                self.cache.set(cache_key("embed", self.model, texts[pos]), vec.tolist(), model=self.model)
        matrix = np.vstack([v for v in vectors if v is not None]).astype(np.float32)
        return _l2_normalize(matrix)


class LocalEmbedder:
    """Open-source embedder run locally on CPU via fastembed (ONNX): free and reproducible.

    Passages and queries are encoded the way BGE models are meant to be used: queries
    get the model's retrieval instruction (``query_embed``), passages do not. Vectors are
    cached per text exactly like provider embeddings.
    """

    def __init__(self, model: str, cache: DiskCache, *, batch_size: int = 64) -> None:
        self.model = model  # e.g. "local/BAAI/bge-large-en-v1.5"
        self.hf_model = model.split("/", 1)[1]
        self.cache = cache
        self.batch_size = batch_size
        self.name = model
        self._impl: Any = None

    def _engine(self) -> Any:
        if self._impl is None:
            from fastembed import TextEmbedding

            self._impl = TextEmbedding(model_name=self.hf_model)
        return self._impl

    def _encode(self, texts: list[str], *, kind: str) -> np.ndarray:
        import sys

        keys = [cache_key("embed", self.model, kind, t) for t in texts]
        vectors: list[np.ndarray | None] = []
        for k in keys:
            got = self.cache.get(k)
            vectors.append(None if got is None else np.asarray(got, dtype=np.float32))
        missing = [i for i, v in enumerate(vectors) if v is None]
        if missing:
            engine = self._engine()
            texts_missing = [texts[i] for i in missing]
            gen = (
                engine.query_embed(texts_missing)
                if kind == "query"
                else engine.passage_embed(texts_missing, batch_size=self.batch_size)
            )
            for n, (pos, vec) in enumerate(zip(missing, gen, strict=True), 1):
                arr = np.asarray(vec, dtype=np.float32)
                vectors[pos] = arr
                self.cache.set(keys[pos], arr.tolist(), model=self.model)
                if len(missing) > 500 and n % 500 == 0:
                    print(f"  local-embedded {n}/{len(missing)}", file=sys.stderr, flush=True)
        matrix = np.vstack([v for v in vectors if v is not None]).astype(np.float32)
        return _l2_normalize(matrix)

    def encode(self, texts: list[str]) -> np.ndarray:
        return self._encode(texts, kind="passage")

    def encode_query(self, texts: list[str]) -> np.ndarray:
        return self._encode(texts, kind="query")


def make_embedder(cache: DiskCache, *, embedder: str) -> Embedder:
    """Instantiate the explicitly configured embedder without silent fallback (G1)."""
    if embedder == "hashing" or embedder.startswith("hashing-"):
        return HashingEmbedder()
    if embedder.startswith("local/"):
        # Open-source model on local CPU: no provider key, no network after download.
        return LocalEmbedder(embedder, cache)
    require_api_key(f"Embedder ({embedder})", model=embedder)
    if embedder.startswith("bedrock/"):
        # Titan Text Embeddings V2 is not enabled for every region on every account;
        # the embedding region is configured separately from the chat model's region.
        import os

        region = os.environ.get("CASEGRAPH_EMBED_AWS_REGION", "ap-south-1")
        return LitellmEmbedder(embedder, cache, batch_size=100, call_kwargs={"aws_region_name": region})
    if embedder.startswith("gemini/"):
        # Free tier: <=100 inputs per batch request and 30k tokens/minute.
        return LitellmEmbedder(embedder, cache, batch_size=100, tokens_per_minute=30_000)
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
        query_vec = getattr(self.embedder, "encode_query", self.embedder.encode)([request.query])[0]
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
        query_vec = getattr(self.embedder, "encode_query", self.embedder.encode)([request.query])[0]
        sims = self.matrix[indices] @ query_vec
        out: list[PassageCandidate] = []
        for j in _ranks(sims, request.top_k):
            if sims[j] <= 0:
                continue
            out.append(candidate_from_record(self.records[indices[j]], float(sims[j]), self.system_id))
        return out
