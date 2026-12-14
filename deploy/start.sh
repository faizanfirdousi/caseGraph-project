#!/usr/bin/env bash
# Boot HydraDB on a fresh local volume, then the CaseGraph API (which reindexes from SQLite).
set -euo pipefail
DATA="${HYDRADB_DATA_DIR:-/tmp/hydradb-data}"
TOKEN="${HYDRADB_TOKEN:-local-development-token-32-bytes}"
export HYDRADB_TOKEN="$TOKEN"
rm -rf "$DATA" && mkdir -p "$DATA"
printf '%s\n' "$TOKEN" > "$DATA/auth-token" && chmod 600 "$DATA/auth-token"

env CLOUD_PROVIDER=local LOCAL_PATH="$DATA" \
    GRAPH_NAMESPACE=default GRAPH_ID=default GRAPH_CELL_ID=cell-0 GRAPH_CELLS=cell-0 \
    GRAPH_NODE_ID=node-0 GRAPH_ADVERTISED_BOLT_ADDR=127.0.0.1:7687 \
    GRAPH_BOLT_NODE_ADDRESSES=node-0=127.0.0.1:7687 \
    GRAPH_AUTH_TOKEN_FILE="$DATA/auth-token" GRAPH_ALLOW_PLAINTEXT=true \
    GRAPH_USAGE_REPORT_ENABLED=false \
    /usr/local/bin/graph-node > /tmp/hydradb.log 2>&1 &

for _ in $(seq 1 90); do
  curl -fsS http://127.0.0.1:9090/readyz >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS http://127.0.0.1:9090/readyz >/dev/null || { echo "HydraDB failed to start"; tail -50 /tmp/hydradb.log; exit 1; }
sleep 3  # let the node finish claiming write placement
echo "HydraDB ready; starting CaseGraph on :${PORT:-7860}"
exec uvicorn casegraph.api.main:app --host 0.0.0.0 --port "${PORT:-7860}"
