#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PORT="${CASEGRAPH_SMOKE_PORT:-18080}"
WORK_DIR="$(mktemp -d)"
trap 'kill "${PID:-0}" 2>/dev/null || true; rm -rf "$WORK_DIR"' EXIT

export CASEGRAPH_BACKEND=kuzu
export CASEGRAPH_WORKSPACE_DIR="$WORK_DIR"
export CASEGRAPH_REGISTRY_PATH="${CASEGRAPH_REGISTRY_PATH:-$WORK_DIR/registry.sqlite}"
export CASEGRAPH_WORKSPACES_DIR="${CASEGRAPH_WORKSPACES_DIR:-$WORK_DIR/workspaces}"
export CASEGRAPH_DEMO_MODE="${CASEGRAPH_DEMO_MODE:-stub}"

.venv/bin/uvicorn casegraph.api.main:app --host 127.0.0.1 --port "$PORT" >"$WORK_DIR/uvicorn.log" 2>&1 &
PID=$!

for _ in $(seq 1 120); do
  if .venv/bin/python -c "import httpx; r = httpx.get('http://127.0.0.1:${PORT}/healthz', timeout=2.0); r.raise_for_status()" 2>/dev/null; then
    break
  fi
  sleep 0.5
done

.venv/bin/python - <<PY
import httpx

base = "http://127.0.0.1:${PORT}"
r_ui = httpx.get(f"{base}/", timeout=5.0)
assert r_ui.status_code == 200 and "FICTIONAL" in r_ui.text, "UI missing FICTIONAL banner"

r_hz = httpx.get(f"{base}/healthz", timeout=5.0)
hz = r_hz.json()
assert hz["status"] == "ok" and hz["snapshots"] == 3, hz

r_sn = httpx.get(f"{base}/snapshots", timeout=5.0)
snaps = r_sn.json()["snapshots"]
assert len(snaps) == 3

r_df = httpx.get(f"{base}/diff", params={"since": snaps[0]["known_at"], "until": snaps[1]["known_at"]}, timeout=5.0)
assert r_df.status_code == 200 and len(r_df.json()["added"]) >= 1

r_dc = httpx.get(f"{base}/discrepancies", timeout=5.0)
assert r_dc.status_code == 200 and len(r_dc.json()["discrepancies"]) >= 3

r_ask = httpx.post(f"{base}/ask", json={"question": "How many shipping containers were damaged at Port Meridian?"}, timeout=15.0)
assert r_ask.status_code == 200 and "answer" in r_ask.json()
print("smoke_test PASS:", {"healthz": hz, "diff_added": len(r_df.json()["added"]), "discrepancies": len(r_dc.json()["discrepancies"]), "ask_status": r_ask.json()["status"]})
PY

