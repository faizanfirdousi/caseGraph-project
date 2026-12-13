"""Shared evidence packer — fairness control for all systems (§7.4)."""

from __future__ import annotations

from dataclasses import dataclass, field

from casegraph.retrieval.protocol import PassageCandidate


@dataclass
class PackedPassage:
    document_id: str
    version_id: str
    passage_id: str
    text: str
    header: str
    score: float
    publisher: str | None
    published_at: str | None
    system: str
    note: str | None = None


@dataclass
class PackedContext:
    passages: list[PackedPassage]
    document_ids: list[str]
    token_estimate: int
    truncated: bool
    context_text: str
    extras: dict = field(default_factory=dict)


def estimate_tokens(text: str) -> int:
    # Cheap deterministic estimate; tiktoken optional later for exact budgets.
    return max(1, (len(text) + 3) // 4)


def pack_candidates(
    candidates: list[PassageCandidate],
    *,
    budget_tokens: int = 4000,
    include_header: bool = True,
    origin_by_document: dict[str, str] | None = None,
    max_documents: int | None = None,
) -> PackedContext:
    """Dedupe, header, round-robin across documents, stop at token budget.

    Near-duplicates collapse to the cluster origin when origin_by_document maps
    document_id -> origin document_id. At most ``max_documents`` unique
    canonical documents are packed when set (e.g. fixed K=5 comparability).
    """
    origin_by_document = origin_by_document or {}

    # Collapse near-duplicates to canonical origin document; preserve multiple
    # distinct chunks per winning source document for round-robin packing.
    by_doc: dict[str, list[PassageCandidate]] = {}
    chosen_source_doc: dict[str, str] = {}
    best_score: dict[str, float] = {}
    notes: dict[str, str] = {}
    for cand in sorted(candidates, key=lambda c: c.score, reverse=True):
        canonical = origin_by_document.get(cand.document_id, cand.document_id)
        if canonical not in chosen_source_doc:
            chosen_source_doc[canonical] = cand.document_id
            best_score[canonical] = cand.score
            if canonical != cand.document_id:
                notes[canonical] = (
                    f"collapsed near-duplicate {cand.document_id} -> origin {canonical}"
                )
        elif cand.document_id != chosen_source_doc[canonical]:
            # Skip chunks from a second near-duplicate copy of the same cluster.
            continue

        rekeyed = PassageCandidate(
            document_id=canonical,
            version_id=cand.version_id,
            passage_id=cand.passage_id,
            text=cand.text,
            score=cand.score,
            publisher=cand.publisher,
            published_at=cand.published_at,
            hop=cand.hop,
            path=cand.path,
            system=cand.system,
            extras=cand.extras,
        )
        by_doc.setdefault(canonical, []).append(rekeyed)

    # Round-robin across top documents (capped at max_documents if provided).
    doc_order = sorted(by_doc.keys(), key=lambda d: best_score[d], reverse=True)
    if max_documents is not None:
        doc_order = doc_order[:max_documents]
        if len(by_doc) > max_documents:
            truncated = True
        else:
            truncated = False
    else:
        truncated = False
    queues = {d: list(by_doc[d]) for d in doc_order}

    packed: list[PackedPassage] = []
    tokens = 0
    seen_passages: set[str] = set()

    while doc_order:
        progressed = False
        next_order: list[str] = []
        for doc in doc_order:
            queue = queues[doc]
            if not queue:
                continue
            cand = queue.pop(0)
            if cand.passage_id in seen_passages:
                if queue:
                    next_order.append(doc)
                continue
            header = ""
            if include_header:
                header = (
                    f"[publisher={cand.publisher or '?'} | published_at={cand.published_at or '?'} "
                    f"| document_id={cand.document_id}]"
                )
            block = f"{header}\n{cand.text}".strip() if header else cand.text
            cost = estimate_tokens(block)
            if packed and tokens + cost > budget_tokens:
                truncated = True
                # Keep doc in rotation only if we stop entirely.
                next_order = []
                queues = {}
                progressed = False
                break
            if not packed and cost > budget_tokens:
                # Always allow at least one passage, truncated note.
                truncated = True
            seen_passages.add(cand.passage_id)
            packed.append(
                PackedPassage(
                    document_id=cand.document_id,
                    version_id=cand.version_id,
                    passage_id=cand.passage_id,
                    text=cand.text,
                    header=header,
                    score=cand.score,
                    publisher=cand.publisher,
                    published_at=cand.published_at,
                    system=cand.system,
                    note=notes.get(cand.document_id),
                )
            )
            tokens += cost
            progressed = True
            if queue:
                next_order.append(doc)
        if truncated and not next_order:
            break
        if not progressed:
            break
        doc_order = next_order

    parts = []
    for i, p in enumerate(packed, start=1):
        body = f"{p.header}\n{p.text}".strip() if p.header else p.text
        parts.append(f"[{i}] {body}")
    context_text = "\n\n".join(parts)

    return PackedContext(
        passages=packed,
        document_ids=[p.document_id for p in packed],
        token_estimate=tokens,
        truncated=truncated,
        context_text=context_text,
    )
