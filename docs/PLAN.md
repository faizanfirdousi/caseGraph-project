# CaseGraph — Plan

Author: agent · Date: 2026-12-13 · Spec: `CaseGraph Architecture and Project Specification.md` (§N)
Status: Phase 0 **complete** (hygiene, backend safety, gate0 corrections, tests green). Phase 1 next.

This file is the working record required by the development prompt. It holds the read-only
audit, the decisions I made, and the ordered plan. It is updated as phases complete.

---

## 1. Audit — what exists vs the spec

### 1.1 `src/casegraph` inventory (one line each)

| File | What it does |
| --- | --- |
| `graph/gateway.py` | The only module importing selfgraph. `GraphGateway` wraps insert/retrieve/diff/entity_id; `from_eval_yaml`; `main_gate0_check`. |
| `graph/build.py` | Builds L2 from the corpus; writes `source_map.json` (`source_version -> version_id`). Progress to stderr. |
| `graph/vocabulary.py` | Controlled `ENTITY_TYPES` / `RELATION_TYPES`; `is_traversable`. |
| `ingestion/register.py` | Registers corpus docs into L1 SQLite (`documents`/`document_versions`/`passages`); `version_id_for_body`. |
| `ingestion/normalize.py` | Unicode/boilerplate normalization + `chunk_text` with char offsets. |
| `ingestion/dedup.py` | Exact SHA-256 + MinHash near-dup clustering (`build_clusters`, `minhash_signature`, `shingles`). |
| `retrieval/protocol.py` | Shared types: `PassageCandidate`, `PassageRecord`, `load_records`. |
| `retrieval/bm25.py` | System A (BM25 via bm25s). |
| `retrieval/vector.py` | Systems B/C. `default_embedder` → `text-embedding-3-small` with key, else `HashingEmbedder(256)`. |
| `retrieval/graph.py` | System D. `GraphRetriever(gateway, records, source_map, depth, k, budget_tokens=4000)`. |
| `retrieval/fusion.py` | Systems E/F. `FusionRetriever` (RRF, k=60). |
| `retrieval/packer.py` | Shared packer: dedup-collapse, header, round-robin, `budget_tokens=4000`. |
| `reasoning/answer.py` | `Answerer`: one prompt, temp 0, disk cache; LLM path if `OPENAI_API_KEY` else deterministic `_mock`. |
| `reasoning/verify.py` | Deterministic citation verifier (`verify_claims`, `quote_in_passage` fuzzy ≥ 0.9). |
| `reasoning/answerability.py` | `AnswerabilityGate` (LLM-free); flags insufficient when ungrounded terms > `max_missing` (default 1). |
| `storage/sqlite.py` | L1 store; creates all 11 spec tables; `claim_key`, `version_id_for`, id helpers. |
| `storage/cache.py` | `DiskCache` + `cache_key(model, prompt_version, question, context_hash)`. |
| `evaluation/multihop.py` | MultiHop-RAG loaders + gold-doc mapping + null detection. |
| `evaluation/splits.py` | Stratified self-defined split (seed 42, dev 25/type, test 100/type). |
| `evaluation/metrics.py` | `answer_correct`, `evidence_metrics`, `normalize_answer`. |
| `evaluation/stats.py` | Bootstrap CI + paired bootstrap diff. |
| `evaluation/runner.py` | Orchestrates A–F, persists results + SQLite. |
| `evaluation/report.py` | Renders `report.md`. |
| `api/__init__.py` | Empty package — **no `main.py`**. |

### 1.2 Tests / scripts / eval / docs / root

| Path | Note |
| --- | --- |
| `tests/` | 8 test files (stats, retrieval, ingestion, claim_key, answerability, gateway_roundtrip, metrics, packer) = 32 tests. |
| `scripts/gate0_probe.py`, `scripts/hydradb_up.sh` | Gate 0 platform probe + HydraDB start. |
| `eval/data/splits.json` | Self-defined split. |
| `docs/gate0.md` | Platform facts **plus over-claims** (see 1.4). |
| `eval.yaml`, `Makefile`, `README.md`, `pyproject.toml`, `.gitignore` | Config/build. No lockfile. No git repo. |

### 1.3 Phase 1–2 items already done (verified)

- **Shared cache** keyed `model+prompt_version+question+context_hash`, temp 0, cost recorded — DONE.
- **Answerer exists** with the §7.5 output shape and an LLM path (`litellm`, JSON mode) — DONE, but offline it is the `_mock` stub and untested online.
- **Deterministic verifier** with fuzzy ≥ 0.9 — DONE.
- **Packer** (§7.4: dedup collapse, header, round-robin, budget) — DONE.
- **Entity id helper** `GraphGateway.entity_id` wrapping `selfgraph.ids.entity_id` — DONE (not yet used in a claim-extraction writer).
- **`claim_key`** — DONE in `storage/sqlite.py`, but **no writer** populates `claims`.
- **MinHash clustering** — DONE in `ingestion/dedup.py` (Phase 2.4 building block).
- **Full SQLite schema** — all 11 spec tables created; only `documents/document_versions/passages/dedup_clusters/eval_runs/eval_results` are written.
- **Gate 0 record** — exists with the build-scaling findings.

### 1.4 Gaps and over-claims (what the last report got wrong)

1. **Answerer is a stub offline.** `_mock` returns the first sentence of the top passage; `Answerer.answer` never abstains. The gate then abstains on **96–100 / 100** questions (`max_missing=1` with ~4 packed passages and no entity grounding), so Accuracy = 0.250 = only nulls; cost 0; Null-R and Cit.Prec are **vacuous**. → Phase 1.
2. **Embedder is `hashing-256`.** B/C/E/F are not real vector baselines. → Phase 1.
3. **D returns ~4 passages** (`budget_tokens=4000` caps the pack); precision is flattered, recall not comparable at equal K. → Phase 1.
4. **Graph misconfig.** `extraction="regex"`, generic entities, built on Kuzu while `eval.yaml` says `hydradb`; a run without `CASEGRAPH_BACKEND=kuzu` silently reads a partial HydraDB graph. → Phase 0 (loud failure) + Phase 5.
5. **No git repo** → no freeze/reproducibility. → Phase 0.
6. **No ORACLE / ALWAYS-ABSTAIN sanity rows** anywhere. → Phase 1.
7. **Report header** prints only model/embedder/config/git — missing backend, graph path, source_map hash, extraction mode; D/F **silently drop** source_map entries missing from the graph (no assert). → Phase 0.
8. **`docs/gate0.md` over-claims.** The "answerability"/"header"/"depth 2 confirmed" ablation conclusions rest on n=20 with overlapping CIs and a stub answerer; must be retracted/softened. → Phase 0.
9. **Product layer missing entirely:** `ingestion/extract.py`, `ingestion/validate.py`, `reasoning/snapshot.py`, `reasoning/discrepancy.py`, `reasoning/independence.py`, `evaluation/funnel.py`, `api/main.py`, `app/streamlit_app.py`, `data/incident/`. → Phases 2–4.
10. **F recomputes** D's graph retrieval (no candidate reuse) → pays graph cost twice. → Phase 1.
11. **Not submission-ready:** no reproduction folder, no deployed site. → see §3.

---

## 2. Decisions (recorded; prompt §"ASK ME ONLY IF")

- **D1 — Reported backend.** HydraDB stays the reported backend; dev/tuning on Kuzu (`CASEGRAPH_BACKEND=kuzu`). Reported numbers require one full HydraDB build (§11). A wrong-backend run must now abort loudly (Phase 0).
- **D2 — Graph writes** go through `GraphGateway` only; direct Cypher is read-only (rule 3).
- **D3 — One client for every LLM call**, disk-cached, temp 0, cost recorded (rule 5). Runs that use the stub answerer / hashing embedder / regex extraction must say so in the report header and their numbers are **not** called results (rule 5).
- **D4 — Incident fixture is synthetic and incident-agnostic**; no code depends on which incident it is (Phase 2.1). Real articles arrive later.
- **D5 — Snapshot `known_at`:** first test whether back-dating is supported on write; if not, use real batch timestamps (spec D7). Record in `gate0.md`.
- **D6 — Deployment target:** package FastAPI + Streamlit as one image; the deployed product runs the **incident fixture** (small, self-contained), never the 609-doc bench graph. Host TBD (blocker B3).
- **D7 — `benchmark/` folder:** reproduction harness only (config + splits + frozen report + `run.sh`/README). It orchestrates `src/casegraph`; **no benchmark-only code paths** (rule 4).
- **D8 — D/F source check.** `gateway.verify_sources` asserts every CaseGraph version in `source_map.json` (its **values**) is a source id present in the graph — `build_graph` writes `source_id = version_id` — and raises `GraphSourceError` otherwise. `source_map` **keys** (graph `source_version`s) are content-derived from the same body, so an equal source-id set implies the same content. Verified: a run against an empty graph aborts with `missing 609/609 expected sources`.

---

## 3. Ordered plan

Legend: S ≈ small, M ≈ medium, L ≈ large.

| Phase | Work | Effort | Exit gate |
| --- | --- | --- | --- |
| **0** | git init + `.gitignore` + lockfile + first commit; backend safety (report header + run record fields; D/F source_map assertion → loud abort); retract `gate0.md` over-claims; tests pass | M | tests pass; a wrong-backend run fails loudly |
| **1** | Real LLM answerer (§7.5, structured, cached); ORACLE + ALWAYS-ABSTAIN rows; real embedder named in report; raise D budget + fixed K=5-by-document; F reuses D's candidates; non-vacuous citation metrics (`citations_made`, Cit.Prec over citing answers only) + abstention rate; verifier tests (fabricated quote rejected, fuzzy 0.9 boundary) | L | ORACLE ≫ ALWAYS-ABSTAIN on non-null; cost > 0; header lists every non-default component |
| **2** | Product core: `data/incident/manifest.json` + synthetic fixture; `ingestion/extract.py` + `validate.py` (structured claims, `time_precision`, explicit entity ids, `insert.facts`); test the explicit-id ⇒ ~linear-build hypothesis on 100 docs; `reasoning/snapshot.py` (batches, snapshot/diff); `reasoning/independence.py`; `reasoning/discrepancy.py`; incident ask pipeline | L | the six fixture invariants (i)–(vi) proven by tests |
| **3** | `api/main.py` (FastAPI, §9.1 endpoints); TestClient tests incl. error cases | M | every endpoint tested |
| **4** | `app/streamlit_app.py` (4 panels, 4 indicators); demo script; **deployment** (Docker + host) | L | 3-minute script runs; site is live |
| **5** | Rebuild bench graph with LLM extraction + explicit ids; tune on **dev** (paired bootstrap CI); funnel + reachability ceiling; 30-relation audit template; freeze (`freeze-v1`, config hash, one test run) | L | tag exists; `report.md` reproduced from cache |
| **6** | README (product, quick start, demo, results naming non-default components, limitations); §14 checklist | M | DoD satisfied |
| **X** | `benchmark/` reproduction folder + deployed site (submission) | M | `benchmark/run.sh` reproduces the frozen table; site usable |

---

## 4. Blockers (asking now)

- **B1 — LLM access.** Phase 1 needs a real answerer + real embedder + (Phase 2) LLM extraction. Need: provider/`OPENAI_API_KEY` (or other), model choice, and a spend limit.
- **B2 — Real incident articles.** Phase 2 builds on a synthetic fixture until these arrive; the real demo needs them (12–18 articles, `data/incident/manifest.json`).
- **B3 — Deploy host.** The submission needs a live site. Need the host/credentials (Fly.io / Render / Railway / HF Spaces / other).

Until answered I proceed with Phase 0 (unblocked) and the synthetic-fixture parts of Phase 2.

---

## 5. Phase 0 — done (verified)

- **Git:** `git init -b main`; hardened `.gitignore` (graphs/stores, dataset download, eval outputs, incident article text, secrets all ignored — 53 files committed, no large blobs); first commit `4eb1eef`. Lockfile already present (`requirements.lock.txt`).
- **Backend safety:** `GatewayConfig.extraction` added; `GraphGateway.backend`, `.graph_description`, `.list_source_ids()`, `.verify_sources()`; runner records backend/graph/source_map hash/extraction/answer_mode/embedder/model/git and **aborts** on a source mismatch; `report.md` header prints every component and a **NOT RESULTS** banner when a stub answerer / hashing embedder / regex extraction is used.
- **Evidence:** `.venv/bin/python -m ruff check src tests scripts` → *All checks passed*; `.venv/bin/python -m pytest -q` → **32 passed**; new `tests/test_backend_safety.py` → 3 passed; a real runner invocation against an empty graph exited 1 with `GraphSourceError: … missing 609/609 expected sources`.
- **gate0.md:** the dev-tuning section is retracted as results and the ablation conclusions (depth / answerability / header) softened to "not conclusive"; measured platform findings (build scaling, resolver behaviour, Kuzu buffer pool) kept.
- **Not verified:** correctness of `_ops.source_ids` on a live HydraDB (no instance running this session) — the same primitive backs the round-trip test on Kuzu only. Flagged for the Phase 5 HydraDB build.
