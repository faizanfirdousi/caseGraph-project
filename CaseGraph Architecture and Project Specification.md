# CaseGraph: Architecture and Project Specification

*Version 1.0 · 12 December 2026 · Solo build, about 48 hours · Benchmark first*

## 1. Project summary

**What it is.** CaseGraph is an evidence-intelligence system. It ingests news documents, keeps every statement tied to the source and passage that made it, tracks three separate clocks (when something happened, when it was published, when CaseGraph learned it), and answers multi-hop questions with citations that can be checked mechanically.

**Research question.** Does a versioned, source-attributed knowledge graph (SelfGraph on HydraDB) beat BM25 and vector retrieval on multi-hop, comparison, temporal and unanswerable news questions, and how much of the remaining error comes from graph extraction rather than retrieval?

**Primary artifact.** A reproducible `make eval` that runs six retrieval systems through the same answer model on MultiHop-RAG and reports per-query-type results with confidence intervals. Everything else exists to support, explain or demonstrate that result.

| Priority | Deliverable |
| --- | --- |
| P0, must ship | SelfGraph on HydraDB working end to end; evaluation harness with baselines; graph retrieval (system D); shared evidence packer with deterministic citation check; one frozen run on the test split; README with the numbers |
| P1, should ship | Answerability and null-query handling; published-date handling for temporal queries; five ablations; failure funnel and extraction audit; non-graph hybrid control (E) and graph hybrid (F) |
| P2, thin demo | Ask panel with validated citations; knowledge-snapshot slider with diff on one curated incident; discrepancy list with review |
| P3, only with spare time | Ego-graph view; larger faithfulness-judge sample; URL or PDF ingestion |

**Out of scope:** multi-user auth, web monitoring, URL scraping, PDFs, learned rankers, a full-corpus graph explorer, Kubernetes, and anything that infers suspects or allegations from graph connections.

## 2. Reconciling the two reviews

Both reviews agree on the concepts: claims over facts, separate clocks, source independence, and one retrieval codebase shared by the app and the eval. They differ on scope. The first designs something closer to a three-month system; the second cuts it down and flags several traps. Three of your answers decide the rest.

**Locked inputs and what they imply**

- **Benchmark numbers matter most.** The eval harness is built before the graph. The graph build is frozen early. Any feature that can change benchmark behavior needs an ablation or gets cut.
- **MultiHop-RAG plus one curated incident.** One codebase, two ingestion profiles. The incident is demo-only and never enters the benchmark corpus.
- **Solo, about 48 hours.** Plan on roughly 36 productive hours; the rest is sleep and slack. No queues, no extra services, a thin UI.

**Where the reviews differed, and the final call**

| Topic | Review 1 | Review 2 | Final |
| --- | --- | --- | --- |
| Unit of information | Source-attributed claim; native relations first, reified nodes if needed | Same, plus a deterministic bridge key | Native SelfGraph relation carrying `source_id`, plus a SQLite `claims` table keyed by `claim_key`. No reified Claim nodes in v1 |
| Time | Five fields (event, published, known, valid\_from, valid\_until) | Three clocks plus `time_precision` and relative-date anchoring | Three clocks plus `time_precision`. valid\_from and valid\_until are dropped; SelfGraph’s supersede behavior covers them |
| Retrieval | Five-weight ranker with intent router | Seed, bounded traversal, source-diverse packing | Review 2. Weighted fusion appears only as system F |
| Citation checking | Deterministic check plus LLM entailment per citation | Deterministic online, LLM entailment offline | Review 2 |
| Discrepancies | Five categories, two-stage pipeline | Only compare claims sharing the same (subject, predicate) | Review 2, limited to numeric, temporal and attribution slots |
| Entity resolution | SelfGraph default, avoid LLM resolution | Strict deterministic merge plus `CANDIDATE_ALIAS` links | SelfGraph `default` tier; near-matches logged as `CANDIDATE_ALIAS`, never merged automatically |
| Source independence | MinHash plus lineage | Same, plus an origin badge | Both. For the benchmark corpus this is annotate-only; no document is removed |
| Benchmark vs product | Not addressed | Map features onto the four MultiHop-RAG query types | Adopted; see section 7.3 |
| UI | Four screens | Two sharp screens, minimal ego-graph | Review 2 |
| Ingestion | URL, PDF, multi-versioning | Local files and SHA-256 versioning | Review 2 |
| Ablation controls | Vector vs graph vs hybrid | Same | Adds a non-graph hybrid (E) so a hybrid win cannot be credited to the graph by default |

**Decisions I made for you.** Each has a default; override any of them.

| ID | Decision | Default | Revisit if |
| --- | --- | --- | --- |
| D1 | SelfGraph build level | `llm=` set for extraction; entity resolution `default`; contradictions warn-only; retrieval BM25 plus BFS | Gate 0 shows extraction quality is poor |
| D2 | Dev vs reporting backend | `KuzuStore` for fast local iteration; every reported number comes from `HydraDBStore` | HydraDB setup is quick enough to use it throughout |
| D3 | Answer model | One fixed, low-cost model at temperature 0 for all systems | Cost per query is higher than expected |
| D4 | Splits | Seeded and stratified: 25 dev queries per type, 100 test queries per type | Fewer than 100 null queries remain after sampling |
| D5 | Context budget | Same token budget for every system (start at 4,000) | Dev shows the budget truncates gold evidence |
| D6 | Scalar claims | Numbers and times live in the SQLite `claims` table; entity-valued claims live in the graph | Gate 0 shows relations can carry typed properties |
| D7 | Incident snapshots | Ingest in 3 or 4 staged batches and record real timestamps | Gate 0 shows `known_at` can be back-dated |
| D8 | UI shell | Streamlit calling FastAPI; same API contract as a later Next.js client | You are faster in Next.js |
| D9 | Faithfulness judge | LLM judge offline, 100 sampled answers per system | Budget allows more |
| D10 | Incident text | Stored locally, not committed to a public repo; repo keeps URLs and hashes | You have redistribution rights |

## 3. Platform facts: verified and unverified

I fetched the SelfGraph README on 12 December 2026. Items marked verified come from it. Everything else is an assumption carried over from the reviews and must pass Gate 0 before the design relies on it.

**Verified in the README**

- Python SDK with `SelfGraph` and `SyncSelfGraph`. Stores include `HydraDBStore` (HydraDB 0.5.0 or later), `KuzuStore` (embedded, no server), `Neo4jStore` and `FalkorDBStore`.
- Writes: `insert.text`, `insert.facts`, `entities.create`, `relations.create(..., event_time=...)`. Entity ids derive from type and name, for example `person:jane-doe`.
- Reads: `retrieve(query, as_of=...)` returns `.context`, `.subgraph` and `.tiers`. Retrieval seeds from keyword (BM25) matches and optional schema synonyms, walks the graph with BFS, and returns source passages. No vector store is needed; embeddings are an opt-in higher tier.
- Versioning: with a schema `max_count` and `contradiction=supersede`, a newer fact retires an older one and history is kept. `graph.diff(since, until)` lists relations added, revised, retired and certified between two known times.
- `check_answerable(question)` is LLM-free and returns a report with a `missing` list of terms it could not ground.
- Levels: `balanced` is the default (spaCy or regex extraction, default entity resolution, BM25 plus BFS). Passing `llm=` turns on LLM extraction only; entity resolution, contradiction judging, embeddings and PageRank are separate opt-ins, and `max_tier` caps cost.

**Not verified; Gate 0 must answer**

1. How `source_id` and the evidence passage attach to a relation, and what retrieval returns (passage text, document id, character offsets?).
2. Whether known time can be set at write time (back-dating) and the exact argument for known-time reads. The README documents `as_of` for event time and known-time diffs but not the read parameter.
3. Whether `insert.text` accepts per-document metadata such as `published_at` or `event_time`.
4. Whether `relations.certify()` exists. Review 1 cites it; the README does not.
5. Bulk write throughput and concurrency safety on HydraDB for roughly 600 articles.
6. How to set BFS depth and passage limits, and whether returned passages are ranked.
7. MultiHop-RAG file layout, evidence fields, query-type labels and any official split.

**Consequence:** every SelfGraph call sits behind one module, `GraphGateway`. A Gate 0 surprise then changes one file instead of the whole codebase.

## 4. Architecture

### 4.1 Layers

```
  Sources:  MultiHop-RAG corpus (~609 articles)  |  curated incident (12-18 articles)
                                   |  local JSON / text
+------------------------------------------------------------------------+
| L1  EVIDENCE LAYER  (SQLite, append-only, source of truth)             |
|     documents, versions, passages with char offsets, dedup clusters,   |
|     ingestion runs (model + prompt versions)                           |
+------------------------------------------------------------------------+
                                   |  extraction
+------------------------------------------------------------------------+
| L2  KNOWLEDGE LAYER                                                    |
|     SelfGraph --> HydraDB (entities, sourced relations, versions)      |
|     + claims table in SQLite (claim_key, spans, review state)          |
+------------------------------------------------------------------------+
                                   |  GraphGateway (the only selfgraph import)
+------------------------------------------------------------------------+
| L3  REASONING LAYER                                                    |
|     seed -> bounded traversal -> evidence pack -> answer -> verify     |
|     answerability | snapshot + diff | discrepancies | independence     |
+------------------------------------------------------------------------+
             |  same functions                    |  same functions
      +--------------+                    +----------------------+
      |  make eval   |                    |  FastAPI  -->  UI    |
      +--------------+                    +----------------------+
```

### 4.2 Design principles

1. **Evidence is never overwritten by knowledge.** L1 is append-only. If extraction is wrong, L2 is rebuilt from L1.
2. **One retrieval codebase.** The eval runner and the API import the same retriever, packer, answerer and verifier. No benchmark-only code paths.
3. **All graph writes go through SelfGraph.** Direct Cypher against HydraDB is read-only, used only for queries the SDK does not expose.
4. **Deterministic first.** LLMs are used for extraction, answering and discrepancy adjudication. Citation checks, dedup, claim keys and metrics are deterministic. The LLM judge runs offline only.
5. **Reproducible by construction.** Pinned package versions, seeded splits, every LLM call cached on disk, every eval run tagged with a git SHA and a config hash.
6. **Attribute, never assert.** The system reports what a source said, not what is true. Unreviewed claims are never presented as established.

### 4.3 Components

| Component | Responsibility | Technology |
| --- | --- | --- |
| Evidence store | Documents, versions, passages, dedup clusters, ingestion runs | SQLite in WAL mode |
| Graph | Entities, sourced relations, versioning, bitemporal reads | SelfGraph over HydraDB 0.5.0 or later |
| GraphGateway | The only module that imports `selfgraph`; read and write wrappers; records raw responses for tests | Python |
| Retrievers | Systems A to F behind one `Retriever` protocol | `bm25s` or `rank-bm25`; numpy or FAISS for vectors |
| Packer | Dedupe, metadata header, token budget, source-diverse ordering; shared by every system | Python |
| Answerer | One prompt, one model, temperature 0, structured output | LLM API with disk cache |
| Verifier | Document exists, quote appears in passage, time constraint holds | Deterministic Python |
| Incident reasoning | Snapshot and diff, discrepancy detection, independence clusters | Python |
| API | Thin HTTP layer over the above | FastAPI |
| UI | Demo shell | Streamlit |
| Eval | Runner, metrics, bootstrap statistics, report generator | Python, `make eval` |

### 4.4 LLM roles

| Role | When | Model policy | Cache key |
| --- | --- | --- | --- |
| Extraction | Ingestion | One pinned model; prompt versioned | `version_id + prompt_version + model` |
| Answering | Online and eval | One model for all systems, temperature 0 | `model + prompt_version + question + context_hash` |
| Discrepancy adjudication | Incident only | Same as answering | Claim pair |
| Faithfulness judge | Offline eval, 100-answer sample | May be a stronger model | Answer hash |

## 5. Data model

### 5.1 Three clocks

| Clock | Meaning | Stored in | Used for |
| --- | --- | --- | --- |
| `event_time` | When the described event happened | SelfGraph relation `event_time`; `claims.event_time` | `as_of` reads |
| `published_at` | When the publisher published | `document_versions`; shown in every passage header | Temporal and comparison questions, ordering |
| `known_at` | When CaseGraph ingested it | SelfGraph known time; `ingestion_runs.known_at` | Snapshot slider, `graph.diff` |

**Relative dates.** News prose says “yesterday” or “last quarter”. The extraction prompt always receives `published_at` and must resolve relative expressions to ISO dates. Each claim carries `time_precision`: `exact`, `day`, `month`, `year`, `inferred_from_pub` or `unknown`.

**Degrade, don’t drop.** A claim with unknown or low-precision time is never hard-filtered out of a temporal query. It is ranked lower and flagged. Hard filtering on a null `event_time` is the quickest way to push recall below plain BM25.

### 5.2 Claims

A claim is a native SelfGraph relation that carries a `source_id` (the document version), plus one row in the SQLite `claims` table. The relation lets the graph traverse it; the row holds the exact quote, character span, review state and scalar value.

```
claim_key = sha256(namespace | version_id | norm(subject) | predicate | norm(value) | sha256(quote))
```

- The same extraction rerun produces the same `claim_key`, so writes are idempotent.
- If a document version or an extracted value changes, the old row is marked `orphaned`. Review decisions are not silently carried to a different claim.
- `char_start` and `char_end` give the UI exact highlight spans for free.
- Entity-valued claims (who, where, which organization) are graph relations. Scalar-valued claims (counts, amounts, times) live in `claims` only, linked to the graph by `subject_id` and `source_id` (decision D6).

### 5.3 Graph vocabulary

Entity types: `Person`, `Organization`, `Location`, `Event`, `Product`. Relation types are a controlled vocabulary of at most about 15, fixed after reading 20 dev documents, for example `LEADS`, `EMPLOYED_BY`, `ACQUIRED`, `INVESTED_IN`, `PARTNERED_WITH`, `COMPETES_WITH`, `LOCATED_IN`, `PARTICIPATED_IN`, `ANNOUNCED`, `ABOUT_EVENT`. A catch-all `RELATED_TO` is allowed in storage but excluded from traversal, because every hop must have a meaningful type and an evidence trail.

Documents and publishers are not graph nodes. They live in SQLite and are referenced by `source_id`, which keeps the graph small and avoids duplicating SelfGraph’s own source versioning.

### 5.4 SQLite schema

```
documents(document_id PK, canonical_url, publisher, title, corpus)               -- corpus: bench | incident
document_versions(version_id PK, document_id, content_hash, body, published_at,
                  retrieved_at, supersedes_version)
passages(passage_id PK, version_id, ordinal, char_start, char_end, text)
dedup_clusters(cluster_id, version_id, role, similarity)                         -- role: origin | derived
ingestion_runs(run_id PK, version_id, profile, status, attempts, error,
               model, prompt_version, known_at, started_at, finished_at)
claims(claim_key PK, version_id, run_id, subject_id, predicate, slot_type,
       value_raw, value_norm, attributed_to, quote, char_start, char_end,
       event_time, time_precision, extraction_confidence, state)                 -- state: active | orphaned
discrepancies(discrepancy_id PK, claim_key_a, claim_key_b, subject_id, predicate,
               verdict, explanation, created_at)
reviews(review_id PK, discrepancy_id, status, note, reviewed_at)                 -- unreviewed | confirmed | dismissed | needs_evidence
eval_runs(run_id PK, git_sha, config_hash, split, started_at)
eval_results(run_id, query_id, system, retrieved_json, context_hash, answer,
             correct, latency_ms, cost_usd)
llm_cache(cache_key PK, response, model, created_at)
```

## 6. Ingestion

### 6.1 Two profiles, one pipeline

| Aspect | `bench` profile | `incident` profile |
| --- | --- | --- |
| Corpus | MultiHop-RAG, about 609 articles | 12 to 18 curated articles |
| Extraction | SelfGraph `insert.text` with LLM extraction | Same, plus a structured claim pass (scalar claims, attributions, `time_precision`) written with `insert.facts` and the `claims` table |
| `known_at` | One run timestamp | 3 or 4 staged batches, real timestamps recorded |
| Dedup | Annotate only; every document stays indexed | Annotate and cluster for independence |
| Review | None | Discrepancy review |
| Quality gate | Manual audit of 30 relations | Automated check on every claim |

The benchmark corpus must stay intact. Gold evidence can point to any copy of a syndicated article, so near-duplicates are annotated, never removed, and every system indexes the same documents.

### 6.2 Lifecycle

1. **Registered.** Read local JSON or text; compute `document_id = sha256(canonical_url)` and `version_id = sha256(document_id + content_hash)`. Titles are never identifiers.
2. **Normalized.** Unicode normalization, boilerplate removal, passage split with character offsets.
3. **Deduplicated.** Exact match by SHA-256; near-duplicate by MinHash (start at Jaccard 0.8). In each cluster the earliest `published_at` is the likely origin; later copies are `derived`.
4. **Extracted.** LLM extraction with `published_at` in the prompt. The run records model and prompt version.
5. **Validated.** Automated tests: every relation has a `source_id`; every quote is a substring of its passage; every entity has a type; every timestamp has a `time_precision`.
6. **Committed.** Written through `GraphGateway`, then read back to confirm.
7. **Ready.** `ingestion_runs.status = committed`.

### 6.3 Operating rules

- **Idempotent reruns.** Skip versions already `committed`. HydraDB identifies nodes by `id`, and plain `CREATE` can duplicate relationships, so use SelfGraph’s write paths and test a double-ingest of the same document early.
- **No transactions.** HydraDB operations auto-commit. A crash can leave a document half written, so a failed run is marked `failed` and redone from the start; it is never resumed in the middle.
- **Concurrency.** A semaphore on LLM extraction (start at 6 to 8). Graph writes stay serial until Gate 0 shows concurrent writes are safe.
- **Versioning.** A changed article body gets a new `version_id` with `supersedes_version` set. The old version stays in L1 and its claims become `orphaned`.

## 7. Retrieval and reasoning

### 7.1 System D: graph retrieval (the system under test)

1. **Seed.** SelfGraph’s own seeding: BM25 keyword matches plus schema synonyms. No LLM in the loop.
2. **Traverse.** `GraphGateway.retrieve(question, depth=k)` walks the graph with BFS to depth k (1, 2 or 3, chosen on dev) and returns the subgraph and source passages.
3. **Candidates.** Passages attached to relations on the traversed subgraph, each tagged with its path, hop distance and document id.
4. **Pack.** The shared packer (7.4).
5. **Answer and verify.** 7.5.

There is deliberately no LLM router, no learned ranker and no reranker. Any of them would blur whether the graph or the extra machinery produced a win.

### 7.2 Systems E and F

E fuses BM25 and vector candidates with reciprocal rank fusion (RRF, k = 60). F fuses vector and graph candidates the same way. There are no tuned weights; each component score is logged separately so a result can always be explained. Comparing F with E isolates what the graph adds inside a hybrid.

### 7.3 MultiHop-RAG query types and product features

The benchmark has four query types, and each maps to one product feature. That keeps the benchmark and the product the same system.

| Query type | Product feature | What the system does |
| --- | --- | --- |
| Inference | Multi-hop evidence path | Traversal to depth 2 or more; the answer returns the graph path and one citation per hop |
| Comparison | Side-by-side claims | The packer guarantees passages for each named entity or publisher; the incident UI shows the discrepancy view |
| Temporal | Event time vs publication time | `published_at` in every passage header; ordering rules; in the incident, `as_of` and `known_at` controls |
| Null | Answerability gate and evidence-gap report | `check_answerable`, a sufficiency rule, and abstention |

Classification is a handful of rules (publisher names, date cues, words like before, after, earlier, later) that only pick packer hints. Gold type labels are used for reporting and are never visible to any system. If no rule fires, the question is handled as an inference question.

### 7.4 Shared evidence packer

Every system, baselines included, passes its candidates through the same packer:

1. Remove duplicate passages. Near-duplicates collapse to the cluster origin, with a note.
2. Prefix each passage with a header: publisher, published date, document id.
3. Order round-robin across distinct documents, using each system’s own ranking within a document, so one long article cannot consume the budget.
4. Stop at the token budget (D5) and record exactly which documents were included.

This is the main fairness control: systems differ only in which candidates they produce.

### 7.5 Answering and citation checking

The answerer returns a structured object.

| Field | Content |
| --- | --- |
| `answer` | Short answer |
| `status` | `supported`, `partially_supported` or `insufficient` |
| `claims` | List of text, `document_id`, quote and `published_at` |
| `graph_path` | Entities and relation types along the path (graph systems only) |
| `independence` | Article count and independent-cluster count |
| `unknowns` | What the evidence does not establish |

**Online verifier (deterministic, no API cost).** The document exists; the quote is a substring, or a fuzzy match of at least 0.9, of a packed passage from that document; the document’s `published_at` satisfies any time constraint in the question. A claim that fails is removed and the status is downgraded.

**Offline faithfulness.** An LLM judge scores whether each passage actually supports its claim, on a 100-answer sample per system. This is a metric, not part of the hot path.

**Confidence is not one number.** The UI shows four separate indicators: retrieval (documents and scores), extraction (`extraction_confidence`), source (independent clusters) and support (verified quote). None is presented as a calibrated probability.

### 7.6 Answerability and broken-chain diagnostics

A question is flagged insufficient when `check_answerable` reports ungrounded terms, or when it names two or more entities or publishers and the pack has no passage for one of them. The threshold is tuned on dev for null precision and recall, and the gate is an ablation (on and off).

In the incident demo, an insufficient result shows where the chain broke: the connected pieces around each seed entity, and the missing bridge between them. This turns the benchmark’s null queries into an evidence-gap report.

### 7.7 Snapshot and diff (incident only)

Two separate controls: **event date** (`as_of`) and **knowledge snapshot** (`known_at`). Choosing a snapshot T reruns the question over what had been committed by T. `graph.diff(T1, T2)` supplies the added, revised and retired relations, drawn as green, amber and grey. The `claims` table is filtered by `ingestion_runs.known_at`. A publication-date filter is never a substitute for known time. If back-dating is unsupported (D7), snapshots are the real batch timestamps, labeled with the publication-date range each batch covers.

### 7.8 Discrepancy detection (incident only)

**Trigger rule.** Two active claims from different independence clusters, with the same resolved `subject_id` and `predicate`, and different `value_norm`. Only three slot types are compared: numeric, temporal and attribution. Numbers are normalized with units. Times are normalized to ISO with their precision, and a date-only value is never compared with a clock time. This keeps candidates few enough for reliable adjudication.

**Adjudication.** An LLM sees only the two quotes and their metadata and returns `compatible`, `differs`, `unclear` or `corrected_by_later_statement`, with a one-sentence explanation.

- A later article is never treated as correct only because it is later.
- Omission is not contradiction and is not flagged.
- Different attributions (police versus witness) are usually compatible.

**Review.** Each candidate is `unreviewed` until the analyst marks it confirmed, dismissed or needing more evidence. Wording is always reported, attributed to or according to, and the system never infers wrongdoing or ranks suspects.

### 7.9 Source independence

From the dedup clusters: the earliest document is the likely origin and later near-copies are derived. The answer panel reads, for example, Supported by 4 articles (1 independent source cluster). It costs no LLM calls. The limit is that MinHash finds copies, not paraphrased rewrites, and the README should say so.

## 8. Evaluation design

### 8.1 Systems

| ID | System | Candidate generation |
| --- | --- | --- |
| A | BM25 | BM25 over fixed-size chunks |
| B | Vector | One frozen embedding model over the same chunks |
| C | Vector plus metadata | B with publisher and date constraints parsed from the question by rules |
| D | Graph | SelfGraph BM25 seeds plus BFS at the depth chosen on dev |
| E | Hybrid, no graph | RRF of A and B |
| F | Hybrid with graph | RRF of B and D |

The comparisons that matter: **D vs A and B** (does the graph help at all), **F vs E** (does the graph add value inside a hybrid), **C vs B** (does metadata alone explain temporal gains).

### 8.2 Fairness controls

- The same documents are indexed for every system, near-duplicates included.
- A, B, C and E share one chunking. D returns SelfGraph’s passages. All retrieval metrics are rolled up to the document level so the units match.
- Same packer, header, token budget, answer model, prompt and temperature.
- Same questions and seeds. Every LLM call is cached, so a rerun is free and exactly reproducible.
- No system sees gold type labels or gold evidence.
- Embedding model, chunk size and RRF k are fixed before the frozen run.

### 8.3 Data, splits and freeze protocol

- MultiHop-RAG has about 609 articles and about 2,500 questions in four types, with gold evidence per question (confirm at Gate 0). I have not confirmed an official test split, so the split here is your own. Say so in the README and ask the organizers what they accept.
- **Dev:** 25 questions per type (100). **Test:** 100 per type (400). Seeded, stratified and disjoint, written to `eval/splits.json` and committed.
- Tune only on dev: chunk size, BFS depth, token budget, answerability threshold, prompts.
- **Freeze** at the planned hour: commit, tag `freeze-v1`, record the config hash, then run the test split once for all six systems. Anything changed afterward is reported as a separate post-freeze run.

### 8.4 Metrics

| Metric | Definition |
| --- | --- |
| Answer accuracy | Deterministic normalized match against the gold answer, following the dataset’s convention |
| Evidence Recall@K | Fraction of gold evidence documents among the documents in the pack; also reported at fixed K = 5 |
| Evidence Precision@K | Fraction of packed documents that are gold |
| MRR | Reciprocal rank of the first gold document |
| Multi-source coverage | Share of multi-evidence questions where every gold document was retrieved |
| Citation precision | Share of cited claims that pass the deterministic verifier |
| Citation faithfulness | Offline LLM judge on the 100-answer sample |
| Null precision and recall | On null questions, with abstention counted as positive |
| p50 and p95 latency, cost per query | From run logs |

Overall results are a macro-average across the four types, always shown beside the per-type breakdown. Dense retrieval can be strong on simple lookups, so the breakdown is where the graph’s real strengths and weaknesses show.

### 8.5 Ablations

Five at most, in priority order:

1. D against A, B and E (graph against no graph).
2. BFS depth 1, 2 and 3.
3. Answerability gate on and off (system D).
4. Date and publisher header on and off (all systems). This tests whether temporal wins come from the graph or only from metadata.
5. Entity resolution `exact` against `default`. It needs a second graph build and is the first ablation to cut.

### 8.6 Where the errors come from

- **Failure funnel.** Each wrong test answer is classed as: (1) gold evidence not in the graph, an extraction miss; (2) in the graph but not reached from the seeds; (3) reached but dropped by the packer; or (4) in the context and still answered wrongly. Counts per system and type.
- **Reachability ceiling.** For D, the share of questions whose gold documents are all within depth k of the seed entities. This is the upper bound traversal can reach.
- **Extraction audit.** Hand-check 30 random relations for entity type, a real evidence quote, and whether the passage supports the relation, and note any entity merge errors. Publish raw counts, not just a percentage.

### 8.7 Statistics

Bootstrap (1,000 resamples over questions) for 95% confidence intervals on every metric, and a paired bootstrap on per-question correctness for differences between systems. Call a difference meaningful only if its paired interval excludes zero. With 100 test questions per type, per-type results are indicative rather than conclusive; say that plainly.

### 8.8 Outputs

`results/<run_id>/` holds one JSONL line per question and system (retrieved document ids, scores, context hash, answer, correctness, latency, cost), plus a generated `report.md` and figures. Commands: `make eval SPLIT=dev|test SYSTEMS=A,B,C,D,E,F` and `make eval-fast` (20 questions).

## 9. Application

### 9.1 API

| Endpoint | Purpose |
| --- | --- |
| `POST /ingest` | Ingest local files or JSON under a profile; returns a job id |
| `GET /jobs/{id}` | Ingestion status (polling is enough; no SSE) |
| `POST /ask` | Question, optional `as_of` and `known_at`; returns the answer object from 7.5 |
| `GET /snapshots` | Batch timestamps |
| `GET /snapshots/{known_at}/claims` | Claims known at that time |
| `GET /diff?since=&until=` | Added, revised and retired relations |
| `GET /discrepancies` | Candidate discrepancies with verdicts |
| `POST /discrepancies/{id}/reviews` | Record a review decision |
| `GET /documents/{version_id}` | Text with claim spans for highlighting |
| `GET /graph/ego?entity=&depth=` | Small neighborhood around one entity (P3) |
| `GET /eval/results` | Latest frozen report |

The frontend never talks to HydraDB. Only `GraphGateway` does.

### 9.2 UI (Streamlit)

1. **Ask.** Question box; answer; status badge; claims, each with its quote highlighted in the source; independence badge; graph path; unknowns and the broken-chain view.
2. **Timeline and snapshot.** A slider across ingestion batches, with event date and knowledge snapshot as separate controls, and diff colors. The same question can be rerun at each snapshot.
3. **Discrepancies.** Side by side: quotes, publisher, published date, cluster, verdict and review buttons.
4. **Results.** Renders the frozen `report.md` and the per-type table.

### 9.3 Demo incident

**Selection criteria.** A real, public event whose reporting evolved over about a week; 12 to 18 articles; at least three discrepancies on numbers, times or attributions; at least one wire-copy cluster; at least one explicit correction; publication dates spread over five or more days. Prefer a transport accident, industrial incident or natural disaster with revised figures. Avoid private individuals as subjects, criminal-allegation framing and contested political events. Keep the text local (D10). Ingest in three batches by publication date.

**Three-minute script.**

1. Ask a question at snapshot 1. The answer comes back with caveats and verified quotes.
2. Move the slider to snapshot 2. The diff shows new claims and one conflict, and a discrepancy appears.
3. Open the discrepancy: two quotes, two clusters, a verdict, a review click.
4. Ask an unanswerable question and show the broken chain.
5. Finish on the results table: where the graph wins and where extraction noise caps it.

## 10. Repository layout

```
casegraph/
  pyproject.toml   Makefile   eval.yaml   README.md
  docs/gate0.md                         # verified vs assumed platform facts
  src/casegraph/
    ingestion/    register.py normalize.py dedup.py extract.py validate.py
    graph/        gateway.py vocabulary.py
    retrieval/    protocol.py bm25.py vector.py graph.py fusion.py packer.py
    reasoning/    answer.py verify.py answerability.py snapshot.py
                  discrepancy.py independence.py
    evaluation/   splits.py metrics.py runner.py stats.py funnel.py report.py
    storage/      sqlite.py cache.py
    api/          main.py
  eval/data/      splits.json
  app/            streamlit_app.py
  tests/
```

**Rule:** `evaluation/runner.py` imports `retrieval`, `reasoning/answer.py` and `reasoning/verify.py`. It never reimplements them.

**Tests that must exist:** a `GraphGateway` write and read round trip; double-ingest idempotency; `claim_key` stability across reruns; the verifier rejecting a fabricated quote; the packer respecting its budget and ordering; every metric on a toy set with hand-computed answers.

## 11. Execution plan

Hours are productive hours, about 36 of the 48 elapsed. Each stage has an exit gate and a fallback. If a gate is missed, take the fallback instead of extending the stage.

| Hours | Work | Exit gate | Fallback |
| --- | --- | --- | --- |
| 0 to 3 | **Gate 0.** Install, pin versions, start HydraDB, build a tiny sourced graph, answer the seven open questions in section 3, inspect MultiHop-RAG | Write and read round trip on HydraDB; source passages come back; answers recorded in `docs/gate0.md` | If HydraDB is not working after 60 minutes, continue on `KuzuStore` and report it. If retrieval does not return passages, look them up in SQLite through `source_id` |
| 3 to 9 | **Eval harness.** Loaders, splits, packer, answerer with cache, metrics, bootstrap. Baselines A, B, C and E, first on 20 questions, then on dev | `make eval-fast` runs end to end and the metric tests pass | Drop C first. Never skip the metric tests |
| 9 to 17 | **Graph build and system D.** Ingest the benchmark corpus, fix the vocabulary after reading 20 documents, run D on dev with the verifier, extraction audit v0 | D produces dev results; the failure funnel runs | If extraction is too slow or costly, use a cheaper pinned model and lower the per-article token cap. Do not subsample the corpus silently; if you must, restrict evaluation to questions whose gold documents are ingested, and say so |
| 17 to 24 | **Tune on dev.** BFS depth, token budget, answerability threshold, prompts. Build F. Run ablations 1 to 4 | Stable dev numbers; ablation scripts run | Cut F, then ablation 5 |
| 24 | **Freeze.** Commit, tag `freeze-v1`, record the config hash | Tag exists | None. Do not unfreeze |
| 24 to 28 | **Final test run** (mostly waiting), then funnel, intervals, reachability ceiling and the 30-relation audit | `report.md` generated | If one system errors, rerun only that system against the same cache |
| 25 to 32 | **Demo, in parallel with the run.** Staged incident ingest, snapshot and diff, discrepancy detection, API, Streamlit | The three-minute script runs end to end | Replace the slider with one tab per batch; show deterministic discrepancy candidates without LLM adjudication |
| 32 to 36 | README, results write-up, demo rehearsal, buffer | Definition of done (section 14) | Ship what passes; label anything unfinished |

### Gate 0 checklist

1. `pip install selfgraph` and `selfgraph[llm]`; record exact versions in a lockfile.
2. Start HydraDB 0.5.0 or later (a local node or Docker, per the SelfGraph README) and verify write, restart, read.
3. Insert two documents with `insert.text` and source ids; call `retrieve`; print the raw result and confirm passages and document ids come back.
4. Insert the same document twice and confirm there are no duplicate nodes or relations.
5. Write one relation with `event_time` and read it back with `as_of`.
6. Run `graph.diff(since, until)` across two inserts and find out whether known time can be set at write time.
7. Time 20 article inserts at concurrency 1 and at 4, and project the full corpus.
8. Open the MultiHop-RAG files: list fields, count questions by type, confirm gold-evidence fields and published dates, check for an official split.
9. Write everything to `docs/gate0.md` and update the list in section 3.

## 12. What to cut, in order

1. Ablation 5 (entity resolution).
2. System F.
3. Ego-graph view (already P3).
4. LLM adjudication of discrepancies; show deterministic candidates only.
5. The slider; use one tab per batch.
6. Streamlit polish. Keep the Results page.

**Never cut:** the freeze protocol, the metric unit tests, the verifier, the failure funnel and the Gate 0 record. These are what make the numbers believable.

## 13. Risks and tripwires

| Risk | Why it matters | Mitigation | Tripwire |
| --- | --- | --- | --- |
| SelfGraph behaves differently from the assumptions | The whole design sits on it | `GraphGateway`; Gate 0 | Any Gate 0 item unresolved at hour 3 means re-plan |
| Extraction cost or time for the full corpus | Blocks the graph and system D | Pinned cheap model, concurrency, disk cache | Build not finished by hour 15 |
| The graph loses to a strong BM25 or vector baseline | It is the headline result | Report it honestly; the funnel explains why; F tests the hybrid case | None. A negative result is a valid result |
| Tuning leaks into the test split | Invalidates the claim | Disjoint splits, freeze tag, post-freeze label | Any test run before hour 24 |
| Wrong entity merges and unsupported relations | Traversal amplifies them | `default` tier, `CANDIDATE_ALIAS`, manual audit | Audit finds more than 20% unsupported relations |
| Null `event_time` hurts temporal questions | Silent recall loss | `time_precision`; degrade, don’t drop | Temporal recall below BM25 on dev |
| False corroboration from syndicated copies | Misleading support counts | Independence clusters | None |
| Unsupported answers | Confident misinformation | Verifier, abstention | Citation precision below 90% on dev |
| Sensitivity of real incidents | Real people could be implicated | Attribute, never assert; no suspect inference; no private individuals | None |
| Scope creep when solo | The benchmark slips | The cut list | Any non-P0 work before hour 17 |

## 14. Definition of done

- `make eval SPLIT=test` reproduces the published table from a clean checkout, using cached LLM responses.
- The results table covers six systems across four query types plus an overall figure, with 95% intervals, plus ablations 1 to 4.
- The failure funnel and reachability ceiling are reported, and the 30-relation audit is published with raw counts.
- The README states that the split is your own, lists the assumptions that Gate 0 settled, and lists known limitations (MinHash finds copies, not rewrites; per-type samples are small).
- The demo shows an incident with three snapshots, at least three discrepancies, answers with verified quotes, and one unanswerable question.
- `docs/gate0.md` separates what was verified from what was assumed.

## 15. Questions only you can answer

1. **Split.** Do the organizers accept a self-defined held-out split of MultiHop-RAG, or do they provide one?
2. **Backend.** Must the reported numbers come from HydraDB specifically? This design assumes yes (D2).
3. **Models and budget.** Which provider and models for extraction and answering, and what is the spend limit? Cost per run is roughly the corpus extraction plus six systems times 500 questions of answering, all cached.
4. **Incident.** Which real event? Use the selection criteria in section 9.3 and avoid anything that implicates private individuals.
5. **UI shell.** Streamlit is the default (D8). Say so if you would rather spend those hours on Next.js.
