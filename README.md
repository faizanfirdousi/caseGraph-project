# CaseGraph

Evidence-intelligence system: ingest news, keep every statement tied to its source passage, track three clocks (event / published / known), and answer multi-hop questions with mechanically checked citations.

**Primary artifact:** `make eval` — six retrieval systems, one answer model, MultiHop-RAG, per-type results with bootstrap CIs.

## Status

Gate 0 complete. See [`docs/gate0.md`](docs/gate0.md).

- Backend for reported numbers: **HydraDB 0.5.0** via Docker (`make hydradb-up`)
- Dev fallback: KuzuStore
- MultiHop-RAG: 609 articles, 2556 questions; **self-defined** stratified split in `eval/data/splits.json` (no upstream official split)
- L1 (SQLite WAL) corpus registration and L2 (SelfGraph) graph build are wired: `make ingest` → `make build-graph`
- Systems A/B/C/E run offline (hashing embedder + extractive answerer); **D/F need the graph** (`make graph` first)
- Full-corpus L2 builds are **superlinear** on both backends (SelfGraph scans an unindexed entity-key table per insert). The dev graph is therefore built on Kuzu (`CASEGRAPH_BACKEND=kuzu`, ~6 min, 8 GB pool); a full HydraDB build is a long one-time step for the reported run. See [`docs/gate0.md`](docs/gate0.md).

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
make hydradb-up
make gate0          # platform probe → data/gate0/
make ingest         # register the benchmark corpus into L1 (idempotent)
make build-graph    # insert corpus into the L2 graph; writes the source-map
make test
make eval-fast      # all six systems; A/B/C/E also run without a graph
# later: make eval SPLIT=dev
```

`make build-graph` writes `data/graphs/source_map.json` (SelfGraph `source_version` →
CaseGraph `version_id`). Systems D/F read it to resolve graph evidence back to
documents; run it before any eval that includes D or F.

HydraDB token default: `local-development-token-32-bytes` (or set `HYDRADB_TOKEN`).

## Layout

```
src/casegraph/   ingestion | graph | retrieval | reasoning | evaluation | storage | workspaces | api
app/static/      Prebuilt static workspace UI (Ask & Verify, Documents, Snapshots & Diff, Discrepancies)
eval/data/       splits.json
benchmark/       PROTOCOL.md, LEDGER.md, configs/eval.yaml, scripts/run.sh
docs/            gate0.md, DEPLOY.md, PRODUCT_PLAN.md, DECISIONS.md
```

## Product Workspaces & Live Ingestion (Phase 1 & Phase 2 Part A)

Run the multi-workspace server locally (set `CASEGRAPH_INGEST_ENABLED=true` for local ingestion/job testing; it defaults to `false` for public safety):
```bash
CASEGRAPH_BACKEND=kuzu CASEGRAPH_INGEST_ENABLED=true .venv/bin/uvicorn casegraph.api.main:app --host 127.0.0.1 --port 8000
# Open http://127.0.0.1:8000/
```
* Registry lives in `data/workspaces/registry.sqlite`; each new workspace uses `data/workspaces/<workspace_id>/{evidence.sqlite, graph.kuzu, uploads/, exports/}`.
* Embedded Kuzu allows one writer per workspace; `WorkspaceManager` maintains a per-handle lock and an LRU cache (`CASEGRAPH_MAX_OPEN_WORKSPACES`, default `3`).
* Legacy `CASEGRAPH_WORKSPACE_DIR` is registered in-place on an empty registry as `"Port Meridian (fictional demo)"`.
* Background ingestion runs via `JobWorker` (`CASEGRAPH_EXTRACT_CONCURRENCY`, default `6`) with preview/cost estimates (`POST /workspaces/{id}/ingest/preview`), SSRF-hardened URL draft fetch (`POST /workspaces/{id}/ingest/fetch`), PDF upload extraction (`pypdf==7.3.1`), non-blocking job queueing (`POST /workspaces/{id}/ingest` -> `202`), per-call `llm_usage` cost tracking with `spend_cap_usd` enforcement, cancellation, retry of failed items, crash recovery, interactive Document Reader (`GET /workspaces/{id}/documents/{version_id}/claims`), and `"Load sample case"` (`POST /workspaces/sample`).

## Try it with a real case

1. Start the server with `CASEGRAPH_INGEST_ENABLED=true`:
   ```bash
   CASEGRAPH_BACKEND=kuzu CASEGRAPH_INGEST_ENABLED=true .venv/bin/uvicorn casegraph.api.main:app --host 127.0.0.1 --port 8000
   ```
2. Create the case `"My incident"`. Add 4 real articles by paste, file upload (`.txt`/`.md`/`.json`/`.html`/`.pdf`), or URL fetch (batch 1, earliest dates), then 4 more (batch 2), then 4 more (batch 3).
3. **Documents** tab shows 12 rows with dedup and batch badges plus per-document cost. Click any row to open the reader and inspect highlighted claims, version switcher, and margin attributions.
4. Ask a question at snapshot 1, move to snapshot 3, and view **Snapshots & Diff** plus at least one conflict in **Discrepancies** (use **"Open in document"** links to jump straight to source spans).
5. Mark a discrepancy `confirmed` or `dismissed` and verify it persists after restarting the server.
6. Click **Export ZIP** to download the case archive (`evidence.sqlite` + `export.json`).

## Spec

See `CaseGraph Architecture and Project Specification.md`.
