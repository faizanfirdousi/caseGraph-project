"""Exact and near-duplicate detection (§6.2 step 3, §7.9).

Exact duplicates share a content hash (SHA-256). Near-duplicates are found with
MinHash over k-shingles at a Jaccard threshold (start at 0.8). Clusters are
*annotate-only* for the benchmark corpus: no document is ever removed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import numpy as np

# 31-bit Mersenne prime keeps (a*x + b) within signed int64 range.
_P = (1 << 31) - 1


@dataclass
class DedupItem:
    version_id: str
    content_hash: str
    text: str
    published_at: str | None = None


@dataclass
class ClusterMember:
    version_id: str
    role: str  # origin | derived
    similarity: float


@dataclass
class Cluster:
    cluster_id: str
    origin_version_id: str
    members: list[ClusterMember] = field(default_factory=list)


def shingles(text: str, *, k: int = 5) -> set[str]:
    tokens = text.lower().split()
    if not tokens:
        return set()
    if len(tokens) < k:
        return {" ".join(tokens)}
    return {" ".join(tokens[i : i + k]) for i in range(len(tokens) - k + 1)}


def _permutations(num_hashes: int, seed: int) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    a = rng.integers(1, _P, size=num_hashes, dtype=np.int64)
    b = rng.integers(0, _P, size=num_hashes, dtype=np.int64)
    return a, b


def _base_hash(token: str) -> int:
    return int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big")


def minhash_signature(
    text: str,
    *,
    num_hashes: int = 128,
    k: int = 5,
    seed: int = 1234567,
) -> np.ndarray | None:
    """Deterministic MinHash signature, or None when there is no text."""
    sh = shingles(text, k=k)
    if not sh:
        return None
    base = np.fromiter((_base_hash(s) % _P for s in sh), dtype=np.int64, count=len(sh))
    a, b = _permutations(num_hashes, seed)
    sig = np.empty(num_hashes, dtype=np.int64)
    for j in range(num_hashes):
        sig[j] = int(np.min((a[j] * base + b[j]) % _P))
    return sig


def jaccard_from_signatures(sig_a: np.ndarray, sig_b: np.ndarray) -> float:
    return float(np.mean(sig_a == sig_b))


def _cluster_id(version_ids: list[str]) -> str:
    material = "|".join(sorted(version_ids))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _find(parent: list[int], x: int) -> int:
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def _union(parent: list[int], x: int, y: int) -> None:
    rx, ry = _find(parent, x), _find(parent, y)
    if rx != ry:
        parent[max(rx, ry)] = min(rx, ry)


def build_clusters(
    items: list[DedupItem],
    *,
    threshold: float = 0.8,
    num_hashes: int = 128,
    k: int = 5,
    seed: int = 1234567,
) -> list[Cluster]:
    """Union exact-hash matches and near-duplicates into annotate-only clusters."""
    if not items:
        return []

    n = len(items)
    parent = list(range(n))

    # Exact duplicates: same content hash.
    by_hash: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        by_hash.setdefault(it.content_hash, []).append(i)
    for group in by_hash.values():
        for j in group[1:]:
            _union(parent, group[0], j)

    # Near-duplicates: compare signatures across distinct content hashes.
    sigs = [minhash_signature(it.text, num_hashes=num_hashes, k=k, seed=seed) for it in items]
    for i in range(n):
        if sigs[i] is None:
            continue
        for j in range(i + 1, n):
            if items[i].content_hash == items[j].content_hash or sigs[j] is None:
                continue
            if jaccard_from_signatures(sigs[i], sigs[j]) >= threshold:
                _union(parent, i, j)

    grouped: dict[int, list[int]] = {}
    for i in range(n):
        grouped.setdefault(_find(parent, i), []).append(i)

    clusters: list[Cluster] = []
    for members in grouped.values():
        order = sorted(members, key=lambda i: (items[i].published_at or "9999", items[i].version_id))
        origin = order[0]
        cluster_members: list[ClusterMember] = []
        for i in order:
            if i == origin or items[i].content_hash == items[origin].content_hash:
                sim = 1.0
            elif sigs[i] is not None and sigs[origin] is not None:
                sim = jaccard_from_signatures(sigs[origin], sigs[i])
            else:
                sim = 1.0
            cluster_members.append(
                ClusterMember(
                    version_id=items[i].version_id,
                    role="origin" if i == origin else "derived",
                    similarity=round(float(sim), 4),
                )
            )
        clusters.append(
            Cluster(
                cluster_id=_cluster_id([items[i].version_id for i in members]),
                origin_version_id=items[origin].version_id,
                members=cluster_members,
            )
        )

    clusters.sort(key=lambda c: c.origin_version_id)
    return clusters
