#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

exec "${PYTHON:-.venv/bin/python}" -m casegraph.evaluation.runner \
  --config benchmark/configs/eval.yaml \
  "$@"

