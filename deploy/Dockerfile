# CaseGraph + HydraDB in one image (e.g. Hugging Face Spaces, Docker SDK, free CPU tier).
# HydraDB is the graph database; SQLite (L1) is the source of truth and is replayed into a
# fresh HydraDB volume on every boot (workspaces/reindex.py), so no LLM calls are needed
# and redeploys never reuse a HydraDB volume (HydraDB 0.5.0 local storage rejects writes
# after a container is recreated on an existing volume).
FROM ghcr.io/hydra-db/hydradb:0.5.0

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN python3 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY app ./app
COPY data/incident ./data/incident
COPY data/workspaces ./data/workspaces
COPY deploy/start.sh /app/start.sh

ENV CASEGRAPH_BACKEND=hydradb \
    CASEGRAPH_PUBLIC_MODE=true \
    CASEGRAPH_INGEST_ENABLED=true \
    CASEGRAPH_DEFAULT_SPEND_CAP_USD=5 \
    CASEGRAPH_STATIC_DIR=/app/app/static \
    CASEGRAPH_WORKSPACES_DIR=/app/data/workspaces \
    CASEGRAPH_REGISTRY_PATH=/app/data/workspaces/registry.sqlite \
    HYDRADB_URI=bolt://127.0.0.1:7687 \
    PORT=7860

# graph-node also writes /var/cache/slatedb, /tmp/graph and $HOME (owned by uid 10001 in
# the base image); hand them to uid 1000, the user Hugging Face Spaces runs as.
RUN chmod +x /app/start.sh \
 && mkdir -p /var/cache/slatedb /tmp/graph /home/graph \
 && chown -R 1000:1000 /app /var/cache/slatedb /tmp/graph /home/graph
ENV HOME=/home/graph
USER 1000
EXPOSE 7860
ENTRYPOINT ["/app/start.sh"]
