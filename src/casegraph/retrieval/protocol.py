"""Shared retrieval types. Every system A–F implements Retriever."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from casegraph.storage.sqlite import EvidenceStore


@dataclass(frozen=True)
class PassageCandidate:
    document_id: str
    version_id: str
    passage_id: str
    text: str
    score: float
    publisher: str | None = None
    published_at: str | None = None
    # Graph systems may attach path / hop metadata.
    hop: int | None = None
    path: tuple[str, ...] = ()
    system: str = ""
    extras: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PassageRecord:
    """One stored passage plus its document metadata (L1 read)."""

    passage_id: str
    version_id: str
    document_id: str
    ordinal: int
    char_start: int
    char_end: int
    text: str
    publisher: str | None
    published_at: str | None
    corpus: str


@dataclass
class RetrievalRequest:
    query: str
    query_id: str
    # Gold type labels must never be visible to systems; packer hints are rule-derived only.
    packer_hints: dict = field(default_factory=dict)
    as_of: str | None = None
    known_at: str | None = None
    top_k: int = 20


@runtime_checkable
class Retriever(Protocol):
    system_id: str

    async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
        """Return ranked passage candidates (pre-packer)."""
        ...


def load_records(store: EvidenceStore, *, corpus: str | None = None) -> list[PassageRecord]:
    """Load all stored passages for a corpus as retrieval records."""
    return [
        PassageRecord(
            passage_id=r["passage_id"],
            version_id=r["version_id"],
            document_id=r["document_id"],
            ordinal=r["ordinal"],
            char_start=r["char_start"],
            char_end=r["char_end"],
            text=r["text"],
            publisher=r["publisher"],
            published_at=r["published_at"],
            corpus=r["corpus"],
        )
        for r in store.iter_passage_rows(corpus=corpus)
    ]
