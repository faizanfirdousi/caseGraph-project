# CaseGraph Benchmark Evaluation Protocol

*Committed prior to any dev tuning. Governed by `benchmark/configs/eval.yaml` and `src/casegraph/evaluation/`.*

---

## 1. Benchmark Dataset and Splits

- **Dataset:** MultiHop-RAG (609 news articles, 2,556 questions across `inference_query`, `comparison_query`, `temporal_query`, and `null_query`).
- **Splits (`eval/data/splits.json`):** MultiHop-RAG ships without an official train/dev/test split (`docs/gate0.md`). CaseGraph defines a seeded (`seed: 42`), stratified, disjoint split:
  - `dev`: 25 questions per type (100 total) — used for all system tuning and ablations.
  - `test`: 100 questions per type (400 total) — held out until `freeze-v1`.
  - `fast`: 20 questions (`splits.fast_limit`) — smoke checks only, never reported as benchmark results.

---

## 2. Scorer Convention (Published Citation)

Answer scoring follows the published MultiHop-RAG evaluation convention:

> Yixuan Tang and Yi Yang (2024). *MultiHop-RAG: Benchmarking Reasoning-Aware Retrieval for Multi-Hop Question Answering.* COLM 2024 (`arXiv:2401.15391`, `github.com/yixuantt/MultiHop-RAG`, `qa_evaluate.py` and `retrieval_evaluate.py`).

- **Answer correctness:** Deterministic normalized exact match (`normalize_answer(pred) == normalize_answer(gold)` in `src/casegraph/evaluation/metrics.py`: lowercase, strip punctuation, collapse whitespace) against the dataset's concise gold strings (`Yes` / `no`, short entity strings, or `"Insufficient information."` for all `null_query` items).
- **Evidence retrieval:** Document-level evaluation (`evidence_metrics` in `src/casegraph/evaluation/metrics.py`) comparing retrieved document IDs against `evidence_list` document IDs at fixed **$K = 5$** unique documents.

---

## 3. Primary Metrics

Every run reports an **overall macro-average** across the four query types alongside the **per-type breakdown**:

1. **Answer Accuracy (`Acc`):** Normalized exact match against gold answer, with 95% bootstrap confidence intervals (1,000 resamples over questions).
2. **Evidence Retrieval at $K=5$ (`Recall@5`, `Prec@5`, `MRR`, `Multi-src`):** Evaluated over unique packed documents up to $K=5$ on non-null queries (`Multi-src` = fraction of multi-evidence questions where all gold documents are retrieved).
3. **Citation & Abstention Metrics:**
   - `citations_made`: total verified/unverified claims emitted.
   - `Cit.Prec`: fraction of cited claims passing deterministic verification (`verify_claims`: document in pack + quote substring or $\ge 0.9$ fuzzy match + temporal constraint), computed **over answers that actually cite** (non-vacuous).
   - `abstention_rate`: share of queries where the system returned `Insufficient information.`
   - `Null-R` / `Null-P`: recall and precision on `null_query` items (abstention counted as positive).
4. **Cost & Latency:** `p50 ms`, `p95 ms`, and mean `cost/query (USD)` from run logs.

Sanity diagnostics (`ORACLE` with gold passages packed; `ALWAYS-ABSTAIN`) are reported alongside systems A–F as **"diagnostic, not a system"** rows.

---

## 4. Primary Comparisons and Statistical Rule

- **Core graph hypothesis:** `D vs A`, `D vs B`, `D vs E` (does graph traversal beat BM25, dense vector, and non-graph hybrid?).
- **Hybrid graph value-add:** `F vs E` (does adding graph retrieval to dense vectors beat BM25+vector hybrid?).
- **Metadata control:** `C vs B` (how much temporal/publisher gain comes from rule-based metadata filtering alone?).
- **Statistical criterion:** 1,000-resample **paired bootstrap** (`src/casegraph/evaluation/stats.py`) on per-question correctness. A difference between two systems is called meaningful only if its 95% paired bootstrap confidence interval excludes zero.

---

## 5. Tuning Governance and Parameter Ranges

### 5.1 Tuning Budget & Caps
- **Dev-tuning cap:** At most **5** dev configurations evaluated per system prior to `freeze-v1`. Every evaluation run must be logged automatically in [`LEDGER.md`](LEDGER.md).
- **Equal tuning budget for baselines:** Systems A, B, C, E receive the same tuning budget as D and F. Shared parameters (`chunk_size`, `chunk_overlap`, `context_budget_tokens`, `top_k`, `passage_header`, `answerability_max_missing`, and answer prompt) are held identical across all six systems within a run. No system-specific prompt tuning, learned rankers, or gold-type visibility are permitted.
- **No test leakage:** Never inspect, tune on, or execute `--split test` prior to `freeze-v1`.

### 5.2 Allowed Parameter Ranges (Dev Tuning Only)

| Parameter | Scope | Allowed Values | Default |
| --- | --- | --- | --- |
| `chunk_size` | Shared (A, B, C, E) | `{256, 512, 768}` | `512` |
| `chunk_overlap` | Shared (A, B, C, E) | `{32, 64, 128}` | `64` |
| `top_k` | Shared candidate pool | `{10, 20, 30}` | `20` |
| `context_budget_tokens` | Shared packer (A–F) | `{2000, 4000, 6000}` | `4000` |
| `bfs_depth` | Graph (D, F) | `{1, 2, 3}` | `2` |
| `rrf_k` | Hybrid RRF (E, F) | `{20, 60, 100}` | `60` |
| `answerability_enabled` | Shared gate (A–F) | `{true, false}` | `true` |
| `answerability_max_missing` | Shared gate (A–F) | `{0, 1, 2, 3}` | `2` |
| `passage_header` | Shared packer (A–F) | `{true, false}` | `true` |
| `store.resolver` | Graph build (D, F) | `{"default", "exact"}` | `"default"` |

---

## 6. Freeze and Test-Split Gate

Before `--split test` is permitted to run:
1. Working git tree is clean (`git status --porcelain` is empty).
2. Annotated or lightweight tag `freeze-v1` exists on `HEAD`.
3. `benchmark/PROTOCOL.md` was committed prior to `freeze-v1`.
4. No stub, hashing, or regex components are active (`answer_mode=llm`, semantic embedder, `extraction=llm`).
5. No prior `test` run exists in `eval_runs` for the same `config_hash` (unless `--rerun-reason` is explicitly supplied and recorded).

