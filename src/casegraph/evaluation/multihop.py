"""MultiHop-RAG loaders. Document ids are sha256(canonical_url) per §6.2."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from casegraph.storage.sqlite import content_hash, document_id_from_url, version_id_for


@dataclass(frozen=True)
class CorpusDoc:
    document_id: str
    version_id: str
    content_hash: str
    url: str
    title: str
    publisher: str
    published_at: str | None
    author: str | None
    category: str | None
    body: str


def load_qa(path: str | Path) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text())


def load_corpus(path: str | Path) -> list[CorpusDoc]:
    raw = json.loads(Path(path).read_text())
    docs: list[CorpusDoc] = []
    for row in raw:
        url = row["url"]
        body = row["body"]
        doc_id = document_id_from_url(url)
        ch = content_hash(body)
        docs.append(
            CorpusDoc(
                document_id=doc_id,
                version_id=version_id_for(doc_id, ch),
                content_hash=ch,
                url=url,
                title=row.get("title") or "",
                publisher=row.get("source") or "",
                published_at=row.get("published_at"),
                author=row.get("author"),
                category=row.get("category"),
                body=body,
            )
        )
    return docs


def corpus_by_url(docs: list[CorpusDoc]) -> dict[str, CorpusDoc]:
    return {d.url: d for d in docs}


def corpus_by_title(docs: list[CorpusDoc]) -> dict[str, CorpusDoc]:
    return {d.title: d for d in docs}


def gold_document_ids(question: dict[str, Any], by_url: dict[str, CorpusDoc]) -> list[str]:
    ids: list[str] = []
    for ev in question.get("evidence_list") or []:
        url = ev.get("url")
        if url and url in by_url:
            ids.append(by_url[url].document_id)
    return list(dict.fromkeys(ids))


def is_null_question(question: dict[str, Any]) -> bool:
    return question.get("question_type") == "null_query"
