# CaseGraph Benchmark Reproduction Harness

This folder contains the benchmark protocol, configuration, run ledger, runner script, and frozen evaluation reports for CaseGraph on **MultiHop-RAG**.

All retrieval, packing, answering, verification, and evaluation logic lives in [`src/casegraph/`](../src/casegraph/); scripts here only invoke that shared codebase (no benchmark-only retrieval or answering code paths).

## Structure

- [`PROTOCOL.md`](PROTOCOL.md) — frozen metrics, primary comparisons, scorer convention, tuning caps, and parameter ranges (committed before any dev tuning).
- [`LEDGER.md`](LEDGER.md) — append-only log of every evaluation run (`eval_runs` backfill + automatic append from `casegraph.evaluation.runner`).
- [`configs/eval.yaml`](configs/eval.yaml) — canonical benchmark config (symlinked at repo root `eval.yaml`).
- [`scripts/run.sh`](scripts/run.sh) — reproducible entrypoint invoking `casegraph.evaluation.runner` with `benchmark/configs/eval.yaml`.
- [`results/`](results/) — frozen evaluation reports (`report.md`, `run_record.json`). Working scratch runs live under root `results/` (gitignored).

## Quick commands

```bash
# From repo root (all `make` targets work identically)
make test
make eval SPLIT=dev SYSTEMS=A,B,C,D,E,F
./benchmark/scripts/run.sh --split dev --systems A,B,C,D,E,F
```

See [`PROTOCOL.md`](PROTOCOL.md) for the test-split freeze gate requirements.

