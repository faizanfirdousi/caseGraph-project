# CaseGraph Product Roadmap & Architecture Plan

*Branch: `product` · Baseline: `main` (`28722f2`) · Benchmark `eval.yaml` config hash: `9419df847ac1acf2`*

---

## 1. Architecture Map of What Exists Today

### 1.1 Layers & Modules (`src/casegraph/`)
| Layer | Module(s) | Current Responsibility |
| --- | --- | --- |
| **Config & Guards** | `config.py` | Explicit mode resolution (`llm`\|`stub`, `hashing`, `regex`), `.env` loading, `require_api_key` (OpenAI + OpenRouter), no silent fallback. |
| **L1 Storage & Cache** | `storage/sqlite.py`, `storage/cache.py` | Thread-safe (`RLock`, `check_same_thread=False`) WAL SQLite store creating 11 tables (`documents`, `document_versions`, `passages`, `dedup_clusters`, `ingestion_runs`, `claims`, `discrepancies`, `reviews`, `eval_runs`, `eval_results`, `llm_cache`); disk-backed JSON LLM cache. |
| **L2 Graph Gateway** | `graph/gateway.py`, `graph/vocabulary.py`, `graph/build.py` | `GraphGateway` is the sole importer of `selfgraph`. Wraps embedded `KuzuStore` and `HydraDBStore`, controlled entity/relation vocabulary, `CANDIDATE_ALIAS` constant, resumable bench graph builder. |
| **Ingestion** | `ingestion/normalize.py`, `register.py`, `dedup.py`, `extract.py`, `validate.py`, `fictional_seed.py` | NFKC normalization & offset-preserving chunking; MinHash near-duplicate clustering (`origin` vs `derived`); LLM structured extraction with `published_at` & `time_precision`; automated validation; idempotent manifest ingestion (`ingest_incident_manifest`). |
| **Retrieval (Frozen Bench Path)** | `retrieval/{protocol,bm25,vector,graph,fusion,packer}.py` | Shared `Retriever` protocol, Systems A–F, shared round-robin packer with dedup collapse and `K=5` document cap. **Untouched by product phases.** |
| **Reasoning** | `reasoning/{answer,verify,answerability}.py`, `reasoning/{snapshot,independence,discrepancy,incident_ask}.py` | `Answerer` + deterministic `verify_claims` + `AnswerabilityGate` (shared with bench). Product modules: SQLite-backed snapshots/diffs with `graph.diff` cross-check, cluster independence badges, discrepancy trigger + LLM adjudication + review persistence, and `ask_incident`. |
| **Evaluation (Frozen Bench Path)** | `evaluation/{multihop,splits,metrics,stats,gates,ledger,runner,report}.py` | MultiHop-RAG harness, freeze gates, and ledger. **Untouched by product phases.** |
| **API & UI** | `api/main.py`, `app/static/index.html` | Single-workspace FastAPI app bootstrapping `CASEGRAPH_WORKSPACE_DIR` synchronously at startup; 3-tab static web UI (Ask & Verify, Snapshots & Diff, Discrepancies). |

---

## 2. Exact Phase-by-Phase Deltas

### Phase 1: Workspaces (Current Phase)
- **Migrations (`src/casegraph/storage/migrations/`):** Add lightweight numbered SQL migration runner (`schema_version` table + `migrations/registry/0001_workspaces.sql` and `migrations/workspace/0001_initial.sql`). Keep `EvidenceStore` backward-compatible for existing callers/tests.
- **Registry & Manager (`src/casegraph/workspaces/`):**
  - `registry.sqlite` (`workspaces` table with opaque `workspace_id`, validated `slug`, `status`, `storage_dir`, `db_filename`, `graph_filename`, `spend_cap_usd`, `spent_usd`).
  - Layout per new workspace: `data/workspaces/<workspace_id>/{evidence.sqlite, graph.kuzu, uploads/, exports/}`.
  - `WorkspaceManager` with thread-safe LRU cache of open handles (`CASEGRAPH_MAX_OPEN_WORKSPACES`, default `3`), clean Kuzu closing on eviction, per-handle `RLock` (documenting Kuzu single-writer constraint), and non-destructive registration of `CASEGRAPH_WORKSPACE_DIR` on empty registry boot.
- **API (`src/casegraph/api/main.py`):** Add `GET/POST /workspaces`, `GET/PATCH/DELETE /workspaces/{id}`, `POST /workspaces/{id}/archive`, `GET /workspaces/{id}/export` (ZIP of `evidence.sqlite` + JSON dump); re-home `/ask`, `/snapshots`, `/snapshots/{known_at}/claims`, `/diff`, `/discrepancies`, `/discrepancies/{id}/reviews`, `/documents/{version_id}` under `/workspaces/{id}/...` while keeping unprefixed routes as aliases to the default workspace.
- **UI (`app/static/index.html`):** Header workspace dropdown (hiding archived/deleted), "New case" modal, Archive & Export buttons, URL hash persistence (`#ws=<id>`), dynamic notice banner, all tabs scoped to active workspace.
- **Tests:** `tests/test_workspaces.py` (migration safety, isolation/no cross-workspace leaks, LRU eviction & reload, slug/path-traversal rejection, archive/soft-delete with `?confirm=<slug>`, export ZIP, legacy alias routes).

### Phase 2: Background Ingestion Jobs
- **Schema:** Workspace SQL migration `0002_jobs.sql` adding `jobs` and `job_items`.
- **Worker & API:** Single in-process DB-polling worker thread (serial graph writes, semaphore-bounded LLM extraction), `POST /workspaces/{id}/ingest` (JSON or multipart `.txt`/`.md`/`.json` -> `202 {job_id}`), `GET /workspaces/{id}/jobs/{job_id}`, `cancel`, `retry` (failed items only), startup crash recovery (`running` -> `failed: interrupted`).
- **UI & Tests:** "Add articles" modal + 1.5s progress polling + error display + tab auto-refresh; async/idempotency/retry/cancel/recovery tests with fake LLM.

### Phase 3: Entity Alias Review
- **Schema & Code:** Migration `0003_aliases.sql` (`candidate_aliases`, `entity_aliases`), `rapidfuzz` (pinned) candidate scoring within same `entity_type`, reversible `resolve_entity(id)` across `discrepancy.py` & `snapshot.py`, `CANDIDATE_ALIAS` relation via `GraphGateway`, `rediscrepancy` job trigger.
- **API & UI:** `GET /workspaces/{id}/aliases`, `decision` (`merge|reject`), `unmerge`; "Aliases" tab with side-by-side quotes and merged-alias labels in discrepancies.

### Phase 4: More Input Channels
- **Dependencies:** `trafilatura` (pinned), `pypdf` or `pymupdf` (pinned), RSS parser (`feedparser`, pinned).
- **Features:** SSRF-hardened URL preview+ingest, page-tracked PDF passages + scanned-PDF OCR warning, `0004_watchers.sql` (`feed_watchers`), URL body-hash change detection with `supersedes_version` and "silently edited" claim flags.

### Phase 5: Extraction Quality, Ontology & Cost Control
- Per-workspace `ontology.json`, `casegraph rebuild` multi-generation claim/graph rebuild + diff approval, `tests/golden_incidents/` + `make extract-eval`, per-call token/`cost_usd` ledger + `spend_cap_usd` pre-call enforcement (`budget_exceeded`).

### Phase 6: Reasoning Features
- `GET .../timeline`, persistent `gaps` table (`0005_reasoning.sql`) re-checked per ingest, `watches` + `watch_events` + `GET .../digest`, richer discrepancy slots, plain per-publisher correction/revision counts (no reliability scores), verified multi-turn Q&A.

### Phase 7: Interface
- Document reader with `char_start/char_end` claim highlights + version switcher, `GET .../graph/ego` (depth $\le 2$, $\le 60$ nodes, vendored JS renderer), append-only analyst notes/tags, Markdown/DOCX/PDF case brief export with attribution & `UNREVIEWED` labels.

### Phase 8: Access, Collaboration, Governance
- Argon2 user auth, session/API token middleware on every workspace route, `viewer|analyst|admin` RBAC, `audit_log`, discrepancy comments/assignments, rate limits, encrypted BYOK key, SQLite repository interface (Postgres-ready without migrating yet).

### Phase 9: Trust & Safety
- Automated response/export attribution scanner tests, zero person-ranking endpoints/UI, private-individual entity concentration warning banner, 4-signal confidence invariant tests.

### Phase 10: Operations
- GitHub Actions CI (cached eval + smoke test), JSON structured logging (`request_id`, `workspace_id`), `/healthz` + `/metrics`, workspace backup/restore script + test, `docs/OPERATIONS.md`.

---

## 3. Risks & Mitigations

| Risk | Mitigation |
| --- | --- |
| **Kuzu single-writer & RAM limits under multiple workspaces** | `WorkspaceManager` enforces per-handle `RLock`, modest `kuzu_buffer_mb=256`, and LRU eviction (`CASEGRAPH_MAX_OPEN_WORKSPACES=3`) that waits on active leases before closing Kuzu cleanly. |
| **Accidental modification of frozen benchmark path** | Keep `retrieval/*`, `reasoning/answer.py`, `reasoning/verify.py`, `evaluation/*`, and `benchmark/*` untouched; verify `config_hash('benchmark/configs/eval.yaml')` before and after every phase. |
| **Breaking existing tests or `smoke_test.sh`** | Keep `EvidenceStore` compatible for direct callers, preserve unprefixed legacy API routes as aliases to the default workspace, and isolate test/smoke registries via env vars. |
| **Path traversal or untrusted workspace identifiers** | Generate opaque UUID4 `workspace_id`s on the server; validate slugs (`^[a-z0-9][a-z0-9-]{1,40}$`); never construct filesystem paths from user strings. |
| **L1 append-only violation** | Soft-delete workspaces (`status='deleted'`), version documents via `supersedes_version`, orphan outdated claims instead of deleting/mutating evidence rows. |
