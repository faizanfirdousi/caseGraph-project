# CaseGraph benchmark harness (MultiHop-RAG)

Everything needed to rerun the reported numbers. Retrieval, packing, answering and scoring live in
[`src/casegraph/`](../src/casegraph/) and are the same code the product runs; this folder only holds
the protocol, the frozen config, the run ledger, the frozen results and the cached LLM answers.

| Path | What it is |
| --- | --- |
| [`PROTOCOL.md`](PROTOCOL.md) | Metrics, primary comparisons, scorer, split rules (committed before tuning) |
| [`configs/eval.yaml`](configs/eval.yaml) | The frozen config (symlinked as `eval.yaml` at the repo root) |
| [`results/20261214T213812-test/`](results/20261214T213812-test/) | The held-out test run: `report.md`, `run_record.json`, `results.jsonl` (one row per question × system) |
| [`llm_cache/freeze-v1-test-answers.tar.gz`](llm_cache/) | The 3,453 cached Bedrock answers of that run (1.5 MB) |
| [`LEDGER.md`](LEDGER.md) | Every eval run ever made, including scratch and retracted ones |
| [`scripts/fetch_data.sh`](scripts/fetch_data.sh) | Downloads MultiHop-RAG and checks SHA-256 |
| [`scripts/run.sh`](scripts/run.sh) | Runner entrypoint with the frozen config |

## Setup

* **Dataset:** MultiHop-RAG (Tang & Yang, COLM 2024): 609 news articles, 2,556 questions with gold
  answers, 4 types (comparison, inference, temporal, null). It ships **without an official split**, so
  we use a seeded (42), stratified split committed before any tuning (`eval/data/splits.json`):
  **dev 100** (25/type, used for every decision) · **test 400** (100/type, run once) · 2,056 unused.
* **Same for every system:** answer model `bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct`
  (temperature 0, one prompt), 4,000-token context budget, at most 5 documents, publisher/date headers.
* **Graph:** all 609 articles extracted by the LLM into **HydraDB 0.5.0** through SelfGraph 0.3.0.
* **Vector baselines** use `BAAI/bge-base-en-v1.5` run locally (fastembed), with BGE's query instruction.

| System | Retrieval |
| --- | --- |
| A | BM25 |
| B | Vector RAG |
| C | Vector + rule-based publisher/date filters |
| D | HydraDB graph traversal only (SelfGraph BFS, depth 2) |
| E | Hybrid A + B (RRF) |
| F | Hybrid B + D (RRF) |
| **G** | **CaseGraph product: BM25 + HydraDB graph (RRF per document)** |
| H | G + graph facts added to the prompt (ablation) |

## Results: held-out test split (400 questions, tag `freeze-v1`, run `20261214T213812-test`)

Latency is wall time per question including the Bedrock call, measured with 6 questions in flight.
Strict = normalized exact match (pre-registered, primary). Official = MultiHop-RAG's own
`qa_evaluate.py` rule (any shared word). 95% bootstrap intervals in `report.md`.

| System | Acc (strict) | Acc (official) | Recall@5 | Multi-source | Cit. precision | p50 latency | $/question |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A BM25 | 0.730 | 0.740 | 0.662 | 0.367 | 0.818 | 6.0 s | 0.00095 |
| B Vector RAG | 0.645 | 0.650 | 0.574 | 0.287 | 0.822 | 3.9 s | 0.00092 |
| C Vector + metadata | 0.550 | 0.552 | 0.510 | 0.167 | 0.815 | 2.2 s | 0.00085 |
| D Graph only | 0.642 | 0.652 | 0.535 | 0.190 | 0.866 | 4.4 s | 0.00065 |
| E Hybrid A+B | 0.705 | 0.718 | 0.643 | 0.357 | 0.785 | 5.5 s | 0.00094 |
| F Hybrid B+D | 0.682 | 0.693 | 0.639 | 0.370 | 0.829 | 5.7 s | 0.00093 |
| **G CaseGraph** | **0.730** | **0.740** | **0.673** | **0.387** | 0.818 | 5.8 s | 0.00096 |
| H G + facts | 0.725 | 0.738 | 0.655 | 0.357 | 0.812 | 5.8 s | 0.00098 |
| ORACLE (gold docs) | 0.823 | 0.833 | 1.000 | 1.000 | 0.836 | 7.2 s | 0.00091 |

Paired bootstrap on per-question correctness (Δ accuracy, 95% CI):

* **G − B (vector RAG): +0.085 [+0.040, +0.128]: significant.**
* G − E (hybrid): +0.025 [−0.015, +0.065], G − A (BM25): +0.000: ties.
* G − H: +0.005, so putting graph facts in the prompt adds nothing (on dev they hurt; decided before the test run).
* By type, G vs B: comparison **0.56 vs 0.40**, temporal **0.57 vs 0.42**, inference 0.81 vs 0.77.

Honest reading: the graph lifts evidence recall and multi-source coverage and beats vector RAG
clearly, but on this dataset it ties a strong BM25. The answer model's ceiling (ORACLE) is 0.823, so
BM25 already sits within 0.09 of what any retriever can reach with this model.

## Reproduce

Requirements: Python ≥ 3.11, Docker (graph systems only).

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
make data                          # fetch MultiHop-RAG, verify SHA-256
make ingest                        # register the corpus in SQLite
```

### 1. Baselines A, B, C, E with no API key and no cost

The published cache holds every answer of the frozen run. Any cache miss would need the API, so a
placeholder key makes a miss fail loudly instead of spending money.

```bash
git checkout freeze-v1             # the test gate requires HEAD == freeze-v1 and a clean tree
make replay-cache                  # (run on main first, or copy the archive; it was added after the tag)
BEDROCK_MANTLE_API_KEY=placeholder ./benchmark/scripts/run.sh --split test --systems A,B,C,E --concurrency 6
```

**Verified 15 Dec 2026, 06:08 IST:** in a clean `freeze-v1` worktree with only the published archive
and a placeholder key, this made **0 API calls** (2,000 cache hits, $0.00) and reproduced A, B, C and E
**exactly**, including the confidence intervals (replay run `20261215T003001-test`). The vector
baselines recompute their embeddings locally (~10 min on CPU, free).

### 2. Graph systems D, F, G, H (needs a Bedrock key, about $1 and 25 minutes to build)

```bash
HYDRADB_VOLUME=hydradb-bench make hydradb-up
make build-graph                   # LLM extraction of 609 articles into HydraDB (--concurrency 8)
./benchmark/scripts/run.sh --split test --systems A,B,C,D,E,F,G,H --concurrency 6
```

LLM extraction is not byte-for-byte deterministic, so a rebuilt graph can retrieve slightly different
passages for some questions; those questions miss the cache and are answered again by the model.
The answer cache, run record and per-question rows let anyone compare question by question.

### Rules the runner enforces

* `--split test` refuses to run unless the tree is clean, `freeze-v1` points at `HEAD`, `PROTOCOL.md`
  predates the tag and no test run exists yet for this config (rerun only with `--rerun-reason`).
* Every report header states the backend, how the graph was **built** (not what the config says),
  the models and the git SHA. Stub, hashing or regex components mark a run **NOT RESULTS**.
* Do not recreate the HydraDB container on a volume that holds data (`docs/HYDRADB_ISSUES.md`).
