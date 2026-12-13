"""Knowledge snapshots and bitemporal diffs (Step B, §7.7).

Gate 0 established that SelfGraph's `known_at` cannot be back-dated on write and
`published_at` is metadata-only. Therefore SQLite `claims` + `ingestion_runs`
(carrying logical batch `known_at`) are the source of truth for snapshots and diffs.
`GraphGateway.diff` is invoked optionally as a cross-check and any disagreement
is logged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from casegraph.storage.sqlite import EvidenceStore

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SnapshotInfo:
    known_at: str
    profile: str
    n_documents: int
    n_claims: int
    pub_min: str | None
    pub_max: str | None


@dataclass(frozen=True)
class SnapshotClaim:
    claim_key: str
    version_id: str
    document_id: str
    publisher: str | None
    published_at: str | None
    known_at: str
    subject_id: str | None
    predicate: str
    slot_type: str | None
    value_raw: str | None
    value_norm: str | None
    attributed_to: str | None
    quote: str | None
    char_start: int | None
    char_end: int | None
    event_time: str | None
    time_precision: str | None
    extraction_confidence: float | None
    state: str
    time_degraded: bool = False


@dataclass
class SnapshotDiff:
    since: str
    until: str
    added: list[SnapshotClaim] = field(default_factory=list)
    revised: list[tuple[SnapshotClaim, SnapshotClaim]] = field(default_factory=list)
    retired: list[SnapshotClaim] = field(default_factory=list)
    cross_check_warnings: list[str] = field(default_factory=list)


def _row_to_claim(row: Any, *, degraded: bool = False) -> SnapshotClaim:
    return SnapshotClaim(
        claim_key=row["claim_key"],
        version_id=row["version_id"],
        document_id=row["document_id"],
        publisher=row["publisher"],
        published_at=row["published_at"],
        known_at=row["known_at"],
        subject_id=row["subject_id"],
        predicate=row["predicate"],
        slot_type=row["slot_type"],
        value_raw=row["value_raw"],
        value_norm=row["value_norm"],
        attributed_to=row["attributed_to"],
        quote=row["quote"],
        char_start=row["char_start"],
        char_end=row["char_end"],
        event_time=row["event_time"],
        time_precision=row["time_precision"],
        extraction_confidence=row["extraction_confidence"],
        state=row["state"],
        time_degraded=degraded,
    )


def list_snapshots(store: EvidenceStore) -> list[SnapshotInfo]:
    """List logical knowledge snapshots from committed ingestion_runs."""
    rows = store.execute(
        """
        SELECT ir.known_at,
               MIN(ir.profile) AS profile,
               COUNT(DISTINCT dv.document_id) AS n_documents,
               COUNT(DISTINCT c.claim_key) AS n_claims,
               MIN(dv.published_at) AS pub_min,
               MAX(dv.published_at) AS pub_max
        FROM ingestion_runs ir
        JOIN document_versions dv ON dv.version_id = ir.version_id
        LEFT JOIN claims c ON c.run_id = ir.run_id AND c.state = 'active'
        WHERE ir.status = 'committed' AND ir.known_at IS NOT NULL
        GROUP BY ir.known_at
        ORDER BY ir.known_at ASC
        """
    ).fetchall()
    return [
        SnapshotInfo(
            known_at=r["known_at"],
            profile=r["profile"],
            n_documents=int(r["n_documents"]),
            n_claims=int(r["n_claims"]),
            pub_min=r["pub_min"],
            pub_max=r["pub_max"],
        )
        for r in rows
    ]


def claims_at_snapshot(
    store: EvidenceStore,
    known_at: str,
    *,
    as_of: str | None = None,
) -> list[SnapshotClaim]:
    """Return claims known by ``known_at``.

    Degrade, don't drop (§5.1): if ``as_of`` is supplied, claims with known
    ``event_time > as_of`` are excluded, while claims with missing/unknown
    ``event_time`` are retained with ``time_degraded=True`` and ranked lower.
    """
    rows = store.execute(
        """
        SELECT c.*, dv.document_id, dv.published_at, d.publisher, ir.known_at
        FROM claims c
        JOIN ingestion_runs ir ON ir.run_id = c.run_id
        JOIN document_versions dv ON dv.version_id = c.version_id
        JOIN documents d ON d.document_id = dv.document_id
        WHERE ir.status = 'committed'
          AND ir.known_at <= ?
          AND c.state = 'active'
        ORDER BY ir.known_at ASC, c.claim_key ASC
        """,
        (known_at,),
    ).fetchall()

    out: list[SnapshotClaim] = []
    for row in rows:
        ev = row["event_time"]
        prec = row["time_precision"] or "unknown"
        if as_of is not None:
            if ev and prec != "unknown":
                if ev[: len(as_of)] > as_of:
                    continue
                out.append(_row_to_claim(row, degraded=False))
            else:
                out.append(_row_to_claim(row, degraded=True))
        else:
            out.append(_row_to_claim(row, degraded=False))

    if as_of is not None:
        out.sort(key=lambda c: (c.time_degraded, c.known_at, c.claim_key))
    return out


async def diff_snapshots(
    store: EvidenceStore,
    since_known_at: str,
    until_known_at: str,
    *,
    gateway: Any = None,
    graph_since: datetime | str | None = None,
    graph_until: datetime | str | None = None,
) -> SnapshotDiff:
    """Exact SQLite claim diff between ``since_known_at`` and ``until_known_at``.

    When ``gateway`` and graph timestamps are supplied, runs ``gateway.diff``
    as a cross-check and records any disagreement without mutating SQLite results.
    """
    before = {c.claim_key: c for c in claims_at_snapshot(store, since_known_at)}
    after = {c.claim_key: c for c in claims_at_snapshot(store, until_known_at)}

    added_raw = [c for ck, c in after.items() if ck not in before]
    retired_raw = [c for ck, c in before.items() if ck not in after]

    # Identify revisions: same (document_id/publisher or subject_id+predicate) retiring & adding
    retired_by_slot: dict[tuple[str | None, str, str | None], SnapshotClaim] = {}
    for c in retired_raw:
        retired_by_slot[(c.subject_id, c.predicate, c.document_id)] = c

    revised: list[tuple[SnapshotClaim, SnapshotClaim]] = []
    matched_retired: set[str] = set()
    added: list[SnapshotClaim] = []
    for c in added_raw:
        key = (c.subject_id, c.predicate, c.document_id)
        if key in retired_by_slot:
            old = retired_by_slot[key]
            revised.append((old, c))
            matched_retired.add(old.claim_key)
        else:
            added.append(c)

    retired = [c for c in retired_raw if c.claim_key not in matched_retired]
    warnings: list[str] = []

    if gateway is not None and graph_since is not None and graph_until is not None:
        try:
            gdiff = await gateway.diff(graph_since, graph_until)
            g_added = len(getattr(gdiff, "relations_added", []) or [])
            if bool(added) != bool(g_added):
                msg = (
                    f"graph.diff cross-check disagreement for ({since_known_at}..{until_known_at}): "
                    f"sqlite added={len(added)} vs graph relations_added={g_added}"
                )
                _log.warning(msg)
                warnings.append(msg)
        except Exception as exc:  # noqa: BLE001
            msg = f"graph.diff cross-check error: {type(exc).__name__}: {exc}"
            _log.warning(msg)
            warnings.append(msg)

    return SnapshotDiff(
        since=since_known_at,
        until=until_known_at,
        added=added,
        revised=revised,
        retired=retired,
        cross_check_warnings=warnings,
    )
