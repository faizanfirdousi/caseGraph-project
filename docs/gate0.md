# Gate 0 — verified vs assumed platform facts

*Recorded 13 December 2026. SelfGraph `0.3.0`, HydraDB Docker `ghcr.io/hydra-db/hydradb:0.5.0` (build `58390740`), Kuzu `0.11.3`.*

Raw probe output: `data/gate0/probe_hydradb.json`, `data/gate0/probe_kuzu.json` (regenerate with `make gate0` / `python scripts/gate0_probe.py --backend kuzu`).

## Checklist status

| # | Item | Result |
| --- | --- | --- |
| 1 | Install and pin versions | Done. Lockfile: `requirements.lock.txt`. `selfgraph==0.3.0`, extras `[kuzu,llm]`. |
| 2 | Start HydraDB ≥0.5.0; write, restart, read | Done via Docker named volume (`scripts/hydradb_up.sh`). Bind-mount needs uid `10001`/`sudo chown` on Linux; volume avoids that. |
| 3 | Insert two docs with `source_id`; `retrieve` returns passages + ids | Passages return in `result.context` as `SOURCE #n \| …` and in `result.evidence` with `kind=passage`. Passage `source_id` is on `search(..., kinds=["passage"])` hits and on `relations.evidence(id)`, not on `ContextEvidence` itself. |
| 4 | Double-ingest same document | No duplicate entities or relations (`insert.facts` / facts-on-text upsert). |
| 5 | `event_time` write + `as_of` read | Works. Acquisition invisible at `as_of=2023-09-01`, visible at `2023-09-30`. |
| 6 | `graph.diff(since, until)`; known-time write | Diff works (added/retired/revised/certified + `source_versions_added`). **`known_at` cannot be set at write time** (`insert.text` rejects unknown option `known_at`). Known time is write/`created_at`. Use staged real batches (D7 fallback). |
| 7 | Throughput 20 inserts @1 and @4 | HydraDB facts-path (no LLM): ~103 ms/article serial; concurrency 4 wall ≈ serial (~1.0 projected min for 609). Keep graph writes serial until LLM extraction measured. |
| 8 | MultiHop-RAG layout | See below. |
| 9 | This file | Written. |

## Section 3 open questions — answers

### 1. How `source_id` and evidence attach; what retrieval returns

**Verified**

- Relation evidence: `Evidence(source_id, source_version, chunk_id, quote, start_offset, end_offset, confidence)`.
- Attach at write via `evidence: [{"quote": "..."}]` on a relation (inherits call `source_id`) or explicit `source_id`.
- `relations.evidence(relation_id)` returns those records. Offsets were `null` when only a quote was supplied; CaseGraph must keep char spans in SQLite `claims`.
- `retrieve(...)` returns `RetrievalResult` with:
  - `context: str` (prompt-formatted `SOURCE` / `GRAPH` blocks)
  - `context_records`, optional numbered `evidence: [{n, kind, id, text}]`
  - `seeds`, `subgraph` (entities + relations), `tiers`
- Passage document id: use `search(..., kinds=["passage"])` → `hit.passage.source_id` / `source_version`, or map `sv:…:chunk:N` ids through L1 / SelfGraph source tables. **Do not assume `ContextEvidence.id` equals CaseGraph `document_id`.**

### 2. Known time at write; read parameter

**Verified**

- Read: `retrieve(..., known_at=...)` and friends. Alone, `known_at` also sets `as_of`.
- Write: **not supported**. Known time = actual write timestamp (`created_at`).
- Consequence for incident snapshots: ingest in 3–4 real-time batches; label each with the publication-date range covered. Do not back-date.

### 3. `insert.text` metadata / `published_at` / `event_time`

**Verified**

- `insert.text(..., metadata={...}, event_time=...)` accepted. Metadata stored on the source version (`diff.source_versions_added[].metadata`).
- `published_at` is **not** a first-class SelfGraph clock; CaseGraph must treat it as metadata and always copy it into SQLite `document_versions.published_at` and packer headers.

### 4. `relations.certify()`

**Verified — exists.** Review 1 was correct; README omission was the issue. `await graph.relations.certify(id, by="...")` / `uncertify` work on HydraDB and Kuzu.

### 5. Bulk write throughput / concurrency on HydraDB (~600 articles)

**Verified (facts path, no LLM)**

| Mode | 20 inserts wall | Mean / article | Projected 609 |
| --- | --- | --- | --- |
| Serial | ~2.1 s | ~103 ms | ~1.0 min |
| Concurrency 4 | ~2.0 s | ~365 ms (queued) | ~1.0 min |

Concurrency did not improve wall time for structured facts. Full-corpus time will be dominated by **LLM extraction**, not HydraDB writes. Keep graph writes serial (spec §6.3) until an LLM-path measurement says otherwise.

### 6. BFS depth, passage limits, ranking

**Verified**

- `retrieve(query, strategy="bfs"|"dfs"|"ppr", depth=..., k=..., max_nodes=..., budget_tokens=..., seeds=..., rerank=...)`.
- Defaults observed in API: `depth=3`, `k=20`, `max_nodes=200`, `budget_tokens=3000`.
- `budget_tokens` trims assembled context only. `rerank` defaults off; `"lexical"` / `"embeddings"` available.
- Returned passages appear ranked into the context string; search hits carry explicit BM25-like scores.

### 7. MultiHop-RAG layout

**Verified** (files under `data/raw/multihop/`, Hugging Face `yixuantt/MultiHopRAG`)

| File | Rows | Fields |
| --- | --- | --- |
| `corpus.json` | **609** | `title`, `author`, `url`, `source`, `category`, `published_at`, `body` |
| `MultiHopRAG.json` | **2556** | `query`, `answer`, `question_type`, `evidence_list` |

- `question_type` values: `comparison_query` (856), `inference_query` (816), `temporal_query` (583), `null_query` (301).
- Evidence list length: 2 / 3 / 4 for answerable; **0 for all 301 nulls**. Null gold answer is always `Insufficient information.`
- Evidence item fields: `title`, `author`, `url`, `source`, `category`, `published_at`, `fact`.
- Every evidence `url` and `title` joins the corpus (6084/6084).
- Titles and URLs are unique in the corpus.
- **No official train/dev/test split** in the release files. CaseGraph uses a seeded stratified split (`eval/data/splits.json`); README must say so.

## Backend decision (D2)

HydraDB 0.5.0 works end-to-end for Gate 0. **Reported numbers will use `HydraDBStore`.** `KuzuStore` remains the fast local fallback (probe also passed; ~60 ms/article serial facts).

## Design implications locked by Gate 0

1. All SelfGraph I/O stays in `GraphGateway`.
2. Map SelfGraph `source_id` ↔ CaseGraph `version_id` / `document_id` explicitly; packer headers come from SQLite, not from SelfGraph clocks.
3. Char offsets live in SQLite `claims`; do not rely on SelfGraph evidence offsets.
4. Incident `known_at` snapshots = real batch commit times.
5. Use `entity_id(type, name)` for every relation endpoint (`Organization "Acme Corp"` → `organization:acme`, corporate suffixes stripped).
6. Prefer `insert.text(..., facts=...)` / `insert.facts` for idempotent writes; `relations.create` is not the upsert path.

## Full-corpus L2 build — measured 13 December 2026

The build is **superlinear** on both backends. Root cause: SelfGraph resolves each
inserted entity against existing ones through a key table (`_SgEntityKey` on HydraDB,
`K` on Kuzu), but **neither store indexes that key column**, so the lookup scans it on
every insert → O(n²) wall time. `resolver: exact` is the worst case: it maps to
`resolver=None` and forces a full entity scan. `resolver: default` takes the SDK's
`entities_matching` path, which still scans the (unindexed) key table, so the build
stays superlinear.

| Backend (resolver `default`) | 25 | 50 | 75 | 100 docs | Fit | Projected 609 |
| --- | --- | --- | --- | --- | --- | --- |
| HydraDB 0.5.0 | 4.5 s | 17.8 s | 49.0 s | 94.7 s | ~n^2.2 | ~60–90 min |
| Kuzu 0.11.3 | 3.6 s | 10.2 s | 20.0 s | 34.0 s | ~n^1.6 | ~6 min |

- HydraDB rejects `CREATE INDEX` DDL (`OpenCypher parse error`), so the key index
  cannot be added to make the build linear.
- Kuzu needs a large embedded buffer pool: the old 128 MB / 1 GB pool aborts at
  ~125 docs with `Buffer manager exception: Unable to allocate memory!`; with an
  **8 GB** pool the full 609-doc build completes in ~6 min (`data/graphs/dev.kuzu` ≈ 3.4 GB).
- **Consequence:** the dev graph is built on Kuzu (`CASEGRAPH_BACKEND=kuzu`); a full
  HydraDB build is a long one-time step reserved for the reported test run.
- System D/F graph-query latency on the full Kuzu graph is ≈ 11.5 s p50 (BFS + scans),
  well above the lexical systems.

## Dev tuning — INDICATIVE ONLY, not results (13 December 2026)

> **Retracted as results (working rule 5).** These numbers came from a run with a
> **stub answerer**, a **`hashing-256` embedder** and **regex extraction**, and the
> ablations used the **fast split (n=20)**. Accuracy is 0.250 for every system (only
> null questions are handled) and cost is $0.00000, so Null-R and Cit.Prec are
> **vacuous** — nothing meaningful is cited. The ablation conclusions recorded in
> this section are **not supported**: the samples are tiny, the bootstrap intervals
> overlap, and the stub answerer never abstains on its own. Read everything below as
> a smoke test that the harness runs end to end — not as evidence about retrieval
> quality. Phase 1 replaces the stub components; Phase 5 re-tunes on the dev split.

Graph built on Kuzu (`CASEGRAPH_BACKEND=kuzu`), embedder `hashing-256`, answerer `mock` (stub). Indicative run: `results/20261213T075549-dev/`. (The previous note said the answerer was `gpt-4o-mini`; it was the offline stub — corrected.)

**Six systems, dev split (100 questions, 25 per type), macro overall**

| System | Recall@5 | Prec@5 | MRR | Cit.Prec | Null-R | p50 ms |
| --- | --- | --- | --- | --- | --- | --- |
| A (BM25) | 0.638 | 0.354 | 0.730 | 1.000 | 1.000 | 0.6 |
| B (vector) | 0.128 | 0.071 | 0.200 | 1.000 | 1.000 | 3.9 |
| C (vector+meta) | 0.244 | 0.138 | 0.360 | 1.000 | 1.000 | 0.8 |
| D (graph) | **0.491** | **0.471** | 0.726 | 1.000 | 1.000 | 11278 |
| E (A+B RRF) | 0.466 | 0.255 | 0.515 | 1.000 | 1.000 | 4.6 |
| F (B+D RRF) | 0.394 | 0.202 | 0.389 | 1.000 | 1.000 | 11237 |

Citation precision is 1.000 for every system, but this is **vacuous**: the stub answerer cites and the deterministic verifier accepts; nothing is ever rejected. The retrieval columns (Recall@5 / Prec@5 / MRR) compare how the systems **rank passages** and do not reflect answer quality. On ranking alone, D has the best Precision@5 and A the best Recall@5.

**Ablation 2 — BFS depth (system D, fast split, 20 questions) — NOT CONCLUSIVE**

| Depth | Recall@5 | Prec@5 | MRR | Null-R | p50 ms |
| --- | --- | --- | --- | --- | --- |
| 1 | 0.537 | 0.611 | 0.917 | 0.889 | 7797 |
| 2 | 0.606 | 0.731 | 0.917 | 1.000 | 11051 |
| 3 | 0.606 | 0.731 | 0.917 | 1.000 | 11098 |

Depth 3 returned output identical to depth 2 in this run — a **saturation observation** (BFS reaches the whole connected component), not a tuned optimum. Depth 1 looks faster and slightly worse, but at n=20 with overlapping intervals this does not establish a difference. `bfs_depth: 2` is a **reasonable default**, not a confirmed setting; Phase 5 re-tunes it on the dev split with paired bootstrap intervals.

**Ablation 3 — answerability gate off (system D, fast split) — NOT CONCLUSIVE**

With the gate off, D's accuracy falls to 0.000 because the stub answerer never abstains on its own — the gate is the **only** abstention source here. That is a real mechanism-level observation (the gate is load-bearing for null questions when the answerer never abstains), but it is not evidence about answerability quality, and n=20 is too small to tune the gate. Keep `answerability_enabled: true`; re-examine once Phase 1 supplies a real answerer.

**Ablation 4 — passage header off (all systems, fast split) — NOT CONCLUSIVE**

Removing the publisher/date header left Recall@5 roughly unchanged in this 20-question run (A 0.745, B 0.231, C 0.338, D 0.606, F 0.509). This does **not** establish that the header is irrelevant. Keep the header: it carries the publisher/date provenance the product requires.

**Latency note.** D and F are ~11 s p50 on the full Kuzu graph versus <10 ms for the lexical systems — the graph query cost (seed scan + BFS over an unindexed store) dominates. This is the main tuning liability and the reason tuning ran on the fast split.

## Still assumed (not blocking Gate 0)

- LLM extraction quality and cost on the full 609-article corpus.
- Whether SelfGraph’s default BM25 seed tier is enough for MultiHop-RAG entity mentions without embeddings.
- Exact gold-answer normalization convention beyond string equality / null phrase (confirm against dataset paper when implementing metrics).
