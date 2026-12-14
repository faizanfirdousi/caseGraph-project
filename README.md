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

## Working on one branch (freeze & verify)

Product and benchmark work share a single branch, `main`. The pre-merge baselines are preserved as
tags — `pre-merge-main` and `pre-merge-product` — and are the only backup of those states.

* **`make verify`** runs the whole safety net in one shot: `lint` → `test` → `check-frozen`
  (the freeze tripwire). Use it before every commit.
* **`make check-frozen`** (`scripts/check_frozen.sh`) diffs the FROZEN reasoning/retrieval paths
  (`reasoning/answer.py`, `reasoning/verify.py`, `reasoning/answerability.py`, `retrieval/`) against
  the `freeze-v1` tag (falling back to `pre-merge-main` before the tag exists) and pins the answer
  prompt hash (`13f2895cdc2058fc`). Intentional benchmark changes must be re-frozen under a new tag.
* **Public mode.** Set `CASEGRAPH_PUBLIC_MODE=true` for the deployed demo: every state-changing route
  (`POST`/`PUT`/`PATCH`/`DELETE`) returns `403` except `/ask` and `/workspaces/{id}/ask`, which stay
  live and are rate-limited (`ask_rate_limit`, default 30/min). `tests/test_public_mode.py` enumerates
  the routes programmatically so a newly added write route cannot silently slip through.
* **Held-out test runs** are refused unless the tree is clean, `freeze-v1` points at `HEAD`,
  `PROTOCOL.md` predates the tag, and no `split='test'` run exists yet for the current config hash
  (`9419df847ac1acf2`). The full procedure — including running from a detached worktree and copying
  (never symlinking) the corpus DB, graph, source map, and LLM cache — is in
  [`docs/FREEZE_PROCEDURE.md`](docs/FREEZE_PROCEDURE.md).
* **Rerun policy.** The `eval_runs` row is written at the *end* of a run, so a run that dies midway
  writes no row and cannot block its own rerun. If a row *does* exist, rerun only the failed system(s)
  against the same LLM cache and pass `--rerun-reason '<why>'` (the only override the gate accepts).

## Results

_Skeleton — filled in after the frozen `freeze-v1` test run. Until then, numbers under `results/`
are dev scratch runs marked **NOT RESULTS**._

The published table is the frozen run under [`benchmark/results/<run_id>/`](benchmark/results/):
`report.md` (overall macro-average, per-type breakdown, paired-bootstrap comparisons, latency/cost),
`run_record.json` (config hash, git SHA, component modes), and `results.jsonl` (one row per
question × system). Reproduce it from a clean checkout against cached LLM responses with
`make eval SPLIT=test` (see [`docs/FREEZE_PROCEDURE.md`](docs/FREEZE_PROCEDURE.md)).

| System | Acc | Recall@5 | Prec@5 | MRR | Cit.Prec |
| --- | --- | --- | --- | --- | --- |
| A — BM25 | — | — | — | — | — |
| B — Vector | — | — | — | — | — |
| C — Vector + metadata | — | — | — | — | — |
| D — Graph | — | — | — | — | — |
| E — Hybrid A+B (RRF) | — | — | — | — | — |
| F — Hybrid B+D (RRF) | — | — | — | — | — |

## Spec

See `CaseGraph Architecture and Project Specification.md`.
