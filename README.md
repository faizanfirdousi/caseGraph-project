# CaseGraph

**An evidence workspace for analysts tracking a developing story.** Drop in the articles; CaseGraph
turns them into a temporal knowledge graph in **HydraDB** (via **SelfGraph**), and every answer comes back
with (1) the **graph path** it used — entity → relation → entity, each edge backed by a source quote —
(2) **verbatim quotes checked mechanically** against the source text, (3) which outlets are actually
**independent**, and (4) what was known **at any earlier snapshot**. When sources disagree (a death toll,
a casualty count), it shows the discrepancy instead of picking one.

Who pays: newsroom verification desks, OSINT / risk-intelligence teams, and compliance or legal
investigators — people who must show *why* they believe a claim, not just state it.

## How it works

| Layer | Store | Role |
| --- | --- | --- |
| L1 evidence | SQLite (WAL) | documents, versions, passages, claims with char spans, ingestion runs, costs — the source of truth |
| L2 graph | **HydraDB 0.5.0** via SelfGraph 0.3.0 | typed entities + relations with evidence, `as_of` / `known_at` reads, BFS traversal; one namespace per case |

Ask = BM25 passages ⊕ HydraDB graph traversal (RRF, per document) → packer with publisher/date headers
→ graph facts appended (never citable) → LLM (JSON) → quote verifier (rejects any quote not verbatim in a
packed passage) → answerability gate → independence clusters.

L2 is always rebuildable from L1 with **no LLM calls** (`workspaces/reindex.py`): the deploy image starts
a fresh HydraDB and replays each case on boot.

## Status (15 Dec 2026)

- **HydraDB is the graph DB for both the product and the benchmark** (`store.backend: hydradb`).
  Kuzu remains only as a local dev fallback.
- Benchmark graph: all 609 MultiHop-RAG articles, **LLM extraction** (Qwen3-Next-80B on Bedrock),
  built into HydraDB in ~25 min (`make build-graph`, `--concurrency 8`). Provenance is read from
  `source_map.hydradb_meta.json` and printed in every report header.
- Earlier dev runs (ledger) used a **regex-extracted Kuzu graph** that was mislabelled `extraction: llm`
  in its report header. That labelling bug is fixed (the header now reports how the graph was *built*);
  those runs are not results.
- MultiHop-RAG has no official split; we use a seeded, stratified, self-defined split
  (`eval/data/splits.json`): dev = 100 (25/type), test = 400.

### HydraDB findings (worth knowing if you build on 0.5.0)

1. Responses are capped by admission control (100k rows, 64 MiB cursor buffer). CaseGraph preloads its
   read cache in keyset pages of 10k (graph retrieval p50 went from 46 s to ~1.5 s on the 609-doc graph).
2. With `CLOUD_PROVIDER=local`, recreating the container on an existing volume makes every later write
   fail (`PutMode::Update not yet implemented by LocalFileSystem`); `docker restart` is fine.
   CaseGraph treats HydraDB as rebuildable from SQLite, so deploys always start on a fresh volume.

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
  (`e8b35c8fbd9f41b7`; the frozen test run is `20261214T213812-test`). The full procedure — including running from a detached worktree and copying
  (never symlinking) the corpus DB, graph, source map, and LLM cache — is in
  [`docs/FREEZE_PROCEDURE.md`](docs/FREEZE_PROCEDURE.md).
* **Rerun policy.** The `eval_runs` row is written at the *end* of a run, so a run that dies midway
  writes no row and cannot block its own rerun. If a row *does* exist, rerun only the failed system(s)
  against the same LLM cache and pass `--rerun-reason '<why>'` (the only override the gate accepts).

## Results

### Held-out test split — the headline

Frozen run `20261214T213812-test` (tag `freeze-v1`): **400 questions** (100 per type), systems A–H,
one answer model (Bedrock Qwen3-Next-80B, temperature 0), 4,000-token packing budget, `pack_k=5`,
LLM-built HydraDB graph (609 documents). Git `164b099` (clean, `non_default: []`), config hash
`e8b35c8fbd9f41b7`, 0 question errors, `$3.11` of Bedrock spend.
Full report: [`benchmark/results/20261214T213812-test/`](benchmark/results/20261214T213812-test/)
(`report.md`, `run_record.json`, `results.jsonl`).

| System | Acc (95% CI) | Acc(official) | Recall@5 | Multi-src | Cit.Prec | p50 ms | $/question |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A — BM25 | 0.730 [0.687, 0.775] | 0.740 | 0.662 | 0.367 | 0.818 | 6006 | 0.00095 |
| B — Vector (bge-base) | 0.645 [0.595, 0.690] | 0.650 | 0.574 | 0.287 | 0.822 | 3926 | 0.00092 |
| C — Vector + metadata | 0.550 [0.500, 0.595] | 0.552 | 0.510 | 0.167 | 0.815 | 2230 | 0.00085 |
| D — Graph only (HydraDB) | 0.642 [0.593, 0.688] | 0.652 | 0.535 | 0.190 | 0.866 | 4354 | 0.00065 |
| E — Hybrid A+B (RRF) | 0.705 [0.662, 0.750] | 0.718 | 0.643 | 0.357 | 0.785 | 5451 | 0.00094 |
| F — Hybrid B+D (RRF) | 0.682 [0.635, 0.725] | 0.693 | 0.639 | 0.370 | 0.829 | 5681 | 0.00093 |
| **G — CaseGraph product** | **0.730 [0.685, 0.772]** | 0.740 | **0.673** | **0.387** | 0.818 | 5787 | 0.00096 |
| H — G + graph facts in prompt (ablation) | 0.725 [0.682, 0.767] | 0.738 | 0.655 | 0.357 | 0.812 | 5836 | 0.00098 |
| ORACLE (gold passages — diagnostic, not a system) | 0.823 [0.785, 0.860] | 0.833 | 1.000 | 1.000 | 0.836 | 7160 | 0.00091 |
| ALWAYS-ABSTAIN (diagnostic) | 0.250 | 0.250 | — | — | — | 0.0 | 0.00000 |

**Reading it honestly.** The product pipeline **G beats the dense-vector baseline B by +0.085 Acc
(paired-bootstrap 95% CI [+0.040, +0.128], significant)** and has the best Recall@5 (0.673) and
Multi-src (0.387). But **G does not beat BM25 (A)** (Δ +0.000), it ties the A+B hybrid E (Δ +0.025),
and the H ablation shows that appending graph facts to the prompt is neutral (Δ +0.005). Graph-only
D is weak — worse than A and E, tied with B. The **ORACLE ceiling (gold passages) is 0.823**, so the
answer model — not retrieval — is the dominant limit on the headline number.

#### Paired comparisons (Δ Acc, 1,000-resample paired bootstrap)

A difference is called meaningful only if its 95% interval excludes zero (PROTOCOL §4).

| Comparison | Δ Acc | 95% CI | Meaningful |
| --- | --- | --- | --- |
| G − B (product vs vector) | +0.085 | [+0.040, +0.128] | **yes** |
| G − E (product vs A+B hybrid) | +0.025 | [-0.015, +0.065] | no |
| G − A (product vs BM25) | +0.000 | [-0.037, +0.035] | no |
| G − H (graph facts in prompt) | +0.005 | [-0.025, +0.037] | no |
| D − A | -0.087 | [-0.138, -0.045] | yes (A better) |
| D − B | -0.003 | [-0.048, +0.040] | no |
| D − E | -0.062 | [-0.105, -0.020] | yes (E better) |
| F − E | -0.022 | [-0.055, +0.010] | no |
| C − B | -0.095 | [-0.140, -0.055] | yes (B better) |

#### Per-type accuracy (test, 100 questions per type)

| System | inference | comparison | temporal | null |
| --- | --- | --- | --- | --- |
| A | 0.810 | 0.540 | 0.580 | 0.990 |
| B | 0.770 | 0.400 | 0.420 | 0.990 |
| C | 0.700 | 0.150 | 0.370 | 0.980 |
| D | 0.800 | 0.370 | 0.410 | 0.990 |
| E | 0.830 | 0.490 | 0.520 | 0.980 |
| F | 0.750 | 0.480 | 0.520 | 0.980 |
| G | 0.810 | 0.560 | 0.570 | 0.980 |
| H | 0.790 | 0.610 | 0.510 | 0.990 |
| ORACLE | 0.920 | 0.710 | 0.720 | 0.940 |

G's edge is concentrated in **comparison questions** (G 0.560 vs B 0.400) — the questions that require
facts to be joined across sources, which is where fusing graph traversal with BM25 helps most — and in
**retrieval recall** across the board.

### Dev split (100 questions, 25/type) — indicative only, NOT the headline

The runs we tuned on. The G/H columns are re-labelled to final naming: in `20261214T210533-dev` the
report's column "G" was the facts-**on** config (final H) and its "H" was facts-off (final G). D's dev
row came from an earlier Gemini-embedder dev config (`c0a2d36a2efa4929`), not the frozen local-bge one.

| System | Acc | Recall@5 |
| --- | --- | --- |
| A | 0.79 | 0.638 |
| B | 0.67 | 0.572 |
| C | 0.57 | 0.538 |
| D | 0.60 | 0.489 |
| E | 0.76 | 0.674 |
| F | 0.69 | 0.648 |
| G | 0.79 | 0.689 |
| H | 0.76 | 0.668 |

### Caveats

- **Self-defined split.** MultiHop-RAG ships no official train/dev/test split. We use a seeded
  (`seed: 42`), stratified split (`eval/data/splits.json`): dev 100, test 400, **2056 questions left
  unused**. Per-type n=100 on test is solid but not large, so per-type deltas are indicative.
- **The vector baseline is not a commercial embedder.** Under the "AWS-only spend, no paid
  embeddings" rule, B/C use a local open-source `BAAI/bge-base-en-v1.5` (fastembed, CPU, cached) —
  smaller than commercial embedders, so B is a *free and reproducible* dense baseline, not a
  state-of-the-art one.
- **Primary metric is strict EM** (`normalize_answer(pred) == normalize_answer(gold)`); the official
  any-shared-token MultiHop-RAG scorer is the secondary `Acc(official)` column.
- **One answer model** (Bedrock Qwen3-Next-80B, temperature 0); the ORACLE row is the ceiling it imposes.
- **H is an ablation**, not a claim: graph facts in the prompt do not raise accuracy.
- **Retrieval + answering only.** The benchmark does not score the product's graph-path provenance,
  three-clock snapshots, or discrepancy detection — those are demonstrated in the live demo
  ([`docs/DEMO.md`](docs/DEMO.md)).

Reproduce from a clean checkout against the cached LLM responses with `make eval SPLIT=test`
(see [`docs/FREEZE_PROCEDURE.md`](docs/FREEZE_PROCEDURE.md)). Per-run records live under
[`benchmark/results/`](benchmark/results/).

## Spec

See `CaseGraph Architecture and Project Specification.md`.
