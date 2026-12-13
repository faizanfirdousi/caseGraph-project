from casegraph.retrieval.bm25 import BM25Retriever
from casegraph.retrieval.fusion import FusionRetriever, by_document, rrf_fuse
from casegraph.retrieval.protocol import PassageCandidate, PassageRecord, RetrievalRequest
from casegraph.retrieval.vector import (
    HashingEmbedder,
    MetadataVectorRetriever,
    VectorRetriever,
    parse_metadata_constraints,
)


def _rec(pid: str, text: str, doc: str, *, publisher="Wire", published_at="2023-01-01") -> PassageRecord:
    return PassageRecord(
        passage_id=pid,
        version_id=f"v-{doc}",
        document_id=doc,
        ordinal=0,
        char_start=0,
        char_end=len(text),
        text=text,
        publisher=publisher,
        published_at=published_at,
        corpus="bench",
    )


def _req(q: str, *, top_k: int = 10) -> RetrievalRequest:
    return RetrievalRequest(query=q, query_id="q", top_k=top_k)


async def test_bm25_ranks_relevant_first():
    records = [
        _rec("p1", "the central bank raised interest rates sharply", "d1"),
        _rec("p2", "a new species of frog was discovered in the amazon", "d2"),
        _rec("p3", "frog populations declined near the amazon river", "d3"),
    ]
    r = BM25Retriever(records)
    out = await r.retrieve(_req("amazon frog"))
    assert out
    assert out[0].document_id in {"d2", "d3"}
    assert all(c.score > 0 for c in out)


async def test_vector_retriever_returns_scored_candidates():
    records = [
        _rec("p1", "acme acquired beta labs", "d1"),
        _rec("p2", "unrelated weather report", "d2"),
    ]
    r = VectorRetriever(records, HashingEmbedder())
    out = await r.retrieve(_req("acme beta labs acquired"))
    assert out
    assert out[0].document_id == "d1"


def test_rrf_fuse_scores_and_order():
    a = PassageCandidate(document_id="d1", version_id="v1", passage_id="p1", text="x", score=1.0, system="A")
    b = PassageCandidate(document_id="d2", version_id="v2", passage_id="p2", text="y", score=1.0, system="A")
    run_a = [a, b]
    run_b = [b, a]
    fused = rrf_fuse([run_a, run_b], k=60, system="E")
    # Both appear at ranks 1 and 2 -> identical fused scores; tie broken by identity ('p1' < 'p2').
    assert [c.passage_id for c in fused] == ["p1", "p2"]
    assert fused[0].score == 1 / 61 + 1 / 62
    assert fused[0].system == "E"


async def test_fusion_retriever_by_document_key():
    records = [
        _rec("p1", "acme acquired beta labs", "d1"),
        _rec("p2", "beta labs was acquired by acme corp", "d2"),
    ]
    a = BM25Retriever(records)
    vec = VectorRetriever(records, HashingEmbedder())
    f = FusionRetriever("F", [vec, a], k=60, key=by_document)
    out = await f.retrieve(_req("acme acquired beta labs"))
    # Document-level fusion must not return the same document twice.
    docs = [c.document_id for c in out]
    assert len(docs) == len(set(docs))


def test_parse_metadata_constraints():
    publishers = ["Reuters", "BBC"]
    pub, date = parse_metadata_constraints("What did Reuters report before 2023?", publishers)
    assert pub == "Reuters"
    assert date == "before:2023"
    pub2, date2 = parse_metadata_constraints("Any BBC coverage after 2024?", publishers)
    assert pub2 == "BBC"
    assert date2 == "after:2024"
    pub3, date3 = parse_metadata_constraints("What happened in the market?", publishers)
    assert pub3 is None and date3 is None


async def test_metadata_retriever_filters_publisher_but_degrades():
    records = [
        _rec("p1", "acme acquired beta labs", "d1", publisher="Reuters"),
        _rec("p2", "acme acquired beta labs", "d2", publisher="BBC"),
    ]
    embedder = HashingEmbedder()
    r = MetadataVectorRetriever(records, embedder, publishers=["Reuters", "BBC"])
    out = await r.retrieve(_req("acme acquired beta labs Reuters"))
    assert out and all(c.publisher == "Reuters" for c in out)

    # Unknown publisher -> degrade, not drop.
    r2 = MetadataVectorRetriever(records, embedder, publishers=["MarketingWeekly"])
    out2 = await r2.retrieve(_req("acme acquired beta labs MarketingWeekly"))
    assert out2
