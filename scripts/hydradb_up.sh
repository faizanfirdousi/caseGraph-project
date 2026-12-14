#!/usr/bin/env bash
# Start a local HydraDB 0.5.0 node for CaseGraph (Docker volume; no sudo/chown).
set -euo pipefail

TOKEN="${HYDRADB_TOKEN:-local-development-token-32-bytes}"
IMAGE="${HYDRADB_IMAGE:-ghcr.io/hydra-db/hydradb:0.5.0}"
NAME="${HYDRADB_CONTAINER:-hydradb}"

docker volume create ${HYDRADB_VOLUME:-hydradb-data} >/dev/null
docker run --rm -v ${HYDRADB_VOLUME:-hydradb-data}:/data alpine sh -c "
  if [ ! -f /data/auth-token ]; then
    printf '%s\n' '${TOKEN}' > /data/auth-token
    chmod 600 /data/auth-token
    chown 10001:10001 /data/auth-token
  fi
  chown 10001:10001 /data || true
"

docker rm -f "${NAME}" >/dev/null 2>&1 || true
docker run -d --name "${NAME}" \
  -p 127.0.0.1:7687:7687 -p 127.0.0.1:8443:8443 -p 127.0.0.1:9090:9090 \
  -v ${HYDRADB_VOLUME:-hydradb-data}:/data \
  -e CLOUD_PROVIDER=local -e LOCAL_PATH=/data \
  -e GRAPH_NAMESPACE=default -e GRAPH_ID=default \
  -e GRAPH_CELL_ID=cell-0 -e GRAPH_CELLS=cell-0 -e GRAPH_NODE_ID=node-0 \
  -e GRAPH_ADVERTISED_BOLT_ADDR=127.0.0.1:7687 \
  -e GRAPH_BOLT_NODE_ADDRESSES=node-0=127.0.0.1:7687 \
  -e GRAPH_AUTH_TOKEN_FILE=/data/auth-token -e GRAPH_ALLOW_PLAINTEXT=true \
  "${IMAGE}" >/dev/null

for i in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:9090/readyz >/dev/null 2>&1; then
    echo "HydraDB ready on bolt://127.0.0.1:7687"
    exit 0
  fi
  sleep 1
done
echo "HydraDB failed to become ready" >&2
docker logs "${NAME}" >&2 || true
exit 1
