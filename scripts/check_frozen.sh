#!/usr/bin/env bash
#
# check_frozen.sh — tripwire for benchmark-integrity ("FROZEN") paths.
#
# The reasoning + retrieval modules that produce the reported benchmark numbers
# must not change during product feature work. This script fails if any FROZEN
# path differs from the freeze baseline, or if the live answer prompt hash moved.
#
# Usage:
#   scripts/check_frozen.sh [BASE_REF]
#   CASEGRAPH_FREEZE_BASE=<ref> scripts/check_frozen.sh
#
# BASE_REF resolves in order: positional arg > $CASEGRAPH_FREEZE_BASE > the
# `freeze-v1` tag > `pre-merge-main` (the Stage-0 baseline, used until a freeze
# tag exists). The comparison is against the working tree, so uncommitted edits
# to a FROZEN path are caught too.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PYTHON="${PYTHON:-.venv/bin/python}"

# Benchmark-integrity paths, established in Stage 0. List reasoning files
# individually: discrepancy.py / incident_ask.py are product code and are
# intentionally NOT frozen. graph/ and evaluation/ hold benchmark logic too but
# evolve pre-freeze (System-D memoization, funnel tooling), so they are not
# listed here; freeze-v1 captures their state.
FROZEN=(
  "src/casegraph/reasoning/answer.py"
  "src/casegraph/reasoning/verify.py"
  "src/casegraph/reasoning/answerability.py"
  "src/casegraph/retrieval"
)

# The live answer prompt must not drift (PROMPT_VERSION + PROMPT, pinned above).
EXPECTED_PROMPT_HASH="13f2895cdc2058fc"

status=0

base="${1:-${CASEGRAPH_FREEZE_BASE:-}}"
if [[ -z "$base" ]]; then
  if git rev-parse --verify --quiet 'freeze-v1^{commit}' >/dev/null; then
    base="freeze-v1"
  else
    base="pre-merge-main"
  fi
fi

if ! git rev-parse --verify --quiet "${base}^{commit}" >/dev/null; then
  echo "check_frozen: baseline ref '${base}' not found." >&2
  exit 2
fi

echo "check_frozen: baseline=${base}"

# --- 1. FROZEN paths must be identical to the baseline -----------------------
drift="$(git diff --name-only "${base}" -- "${FROZEN[@]}")"
if [[ -n "$drift" ]]; then
  echo "check_frozen: FROZEN paths changed vs ${base}:" >&2
  while IFS= read -r f; do
    [[ -n "$f" ]] && echo "  ${f}" >&2
  done <<< "$drift"
  echo "  -> intentional benchmark work must be re-frozen under a new tag." >&2
  status=1
else
  echo "  FROZEN paths: clean (${#FROZEN[@]} paths)"
fi

# --- 2. Answer prompt hash must not move -------------------------------------
prompt_hash="$(PYTHONPATH=src "$PYTHON" - <<'PY'
import hashlib
from casegraph.reasoning.answer import PROMPT, PROMPT_VERSION

blob = (PROMPT_VERSION + "\n" + PROMPT).encode("utf-8")
print(hashlib.sha256(blob).hexdigest()[:16])
PY
)"
if [[ "$prompt_hash" != "$EXPECTED_PROMPT_HASH" ]]; then
  echo "check_frozen: answer prompt hash moved: ${prompt_hash} (expected ${EXPECTED_PROMPT_HASH})" >&2
  status=1
else
  echo "  answer prompt hash: ${prompt_hash} (unchanged)"
fi

if [[ "$status" -eq 0 ]]; then
  echo "check_frozen: OK"
fi
exit "$status"
