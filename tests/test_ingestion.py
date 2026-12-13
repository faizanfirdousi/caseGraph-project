from dataclasses import dataclass

from casegraph.ingestion.dedup import DedupItem, build_clusters
from casegraph.ingestion.normalize import chunk_text, normalize_body
from casegraph.ingestion.register import register_corpus
from casegraph.storage.sqlite import EvidenceStore, content_hash, document_id_from_url, version_id_for


def test_normalize_collapses_whitespace_and_unicode():
    assert normalize_body("  A\tB  \r\n\r\n\r\n C  ") == "A B\n\nC"
    assert normalize_body("ﬁle") == "file"  # NFKC ligature


def test_chunk_offsets_index_normalized_text():
    body = normalize_body(" ".join(f"w{i}" for i in range(50)))
    passages = chunk_text(body, chunk_size=10, overlap=3)
    assert passages[0].ordinal == 0
    assert passages[0].char_start == 0
    for p in passages:
        assert body[p.char_start : p.char_end] == p.text
    # Overlap means the next window starts before the previous ended.
    assert passages[1].char_start < passages[0].char_end


def test_chunk_rejects_bad_overlap():
    import pytest

    with pytest.raises(ValueError):
        chunk_text("a b c", chunk_size=4, overlap=4)


def test_build_clusters_origin_is_earliest_published():
    body = "the quick brown fox jumps over the lazy dog again and again"
    h = content_hash(body)
    items = [
        DedupItem(version_id="v-late", content_hash=h, text=body, published_at="2023-05-01"),
        DedupItem(version_id="v-early", content_hash=h, text=body, published_at="2023-01-01"),
    ]
    clusters = build_clusters(items, threshold=0.8)
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.origin_version_id == "v-early"
    roles = {m.version_id: m.role for m in cluster.members}
    assert roles == {"v-early": "origin", "v-late": "derived"}


def test_build_clusters_separates_unrelated():
    a = "alpha beta gamma delta epsilon zeta eta theta iota kappa"
    b = "one two three four five six seven eight nine ten eleven"
    items = [
        DedupItem(version_id="a", content_hash=content_hash(a), text=a),
        DedupItem(version_id="b", content_hash=content_hash(b), text=b),
    ]
    clusters = build_clusters(items)
    assert len(clusters) == 2


@dataclass
class _Doc:
    document_id: str
    url: str
    title: str
    publisher: str
    published_at: str | None
    body: str


def _doc(url: str, body: str, published_at: str | None = "2023-01-01") -> _Doc:
    return _Doc(
        document_id=document_id_from_url(url),
        url=url,
        title="t",
        publisher="Wire",
        published_at=published_at,
        body=body,
    )


def test_register_corpus_is_idempotent(tmp_path):
    store = EvidenceStore(tmp_path / "cg.sqlite")
    docs = [
        _doc("http://a", "alpha beta " * 200),
        _doc("http://b", "gamma delta " * 200),
    ]
    first = register_corpus(store, docs, chunk_size=32, overlap=4)
    assert first.documents == 2
    assert first.versions == 2
    assert first.passages >= 2

    second = register_corpus(store, docs, chunk_size=32, overlap=4)
    assert second.versions == 0
    assert second.passages == 0
    assert len(store.iter_passage_rows(corpus="bench")) == first.passages
    store.close()


def test_origin_by_document_maps_exact_duplicate(tmp_path):
    store = EvidenceStore(tmp_path / "cg.sqlite")
    body = "identical body text " * 50
    docs = [
        _doc("http://origin", body, published_at="2023-01-01"),
        _doc("http://copy", body, published_at="2023-06-01"),
    ]
    register_corpus(store, docs, chunk_size=32, overlap=4)
    origin = document_id_from_url("http://origin")
    copy = document_id_from_url("http://copy")
    mapping = store.origin_by_document(corpus="bench")
    assert mapping.get(copy) == origin
    assert origin not in mapping
    # version ids are stable across runs.
    assert version_id_for(copy, content_hash(body))
    store.close()
