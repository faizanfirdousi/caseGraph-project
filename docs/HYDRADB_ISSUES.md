# HydraDB 0.5.0 issues found while building CaseGraph

Environment: `ghcr.io/hydra-db/hydradb:0.5.0` (build `58390740`), single node, `CLOUD_PROVIDER=local`,
SelfGraph 0.3.0 (`HydraDBStore`), Linux x86_64, Docker 15 Dec 2026.

## 1. Writes fail permanently after the container is recreated on an existing local volume

**Repro**

```bash
docker volume create hdb
# start with the same flags as scripts/hydradb_up.sh, mounting hdb at /data
docker run -d --name hydradb -v hdb:/data -e CLOUD_PROVIDER=local -e LOCAL_PATH=/data ... ghcr.io/hydra-db/hydradb:0.5.0
# insert facts through SelfGraph -> OK; `docker restart hydradb` -> writes still OK
docker rm -f hydradb
docker run -d --name hydradb -v hdb:/data ...same flags...     # new container, same volume
# any write (e.g. SelfGraph insert.facts -> create_edges) now fails
```

**Client error:** `Neo.DatabaseError.General.UnknownError: internal query execution error`

**Server log:** `object store error: Operation put_opts with mode PutMode::Update not yet implemented by LocalFileSystem(file:///data)` ("Bolt suppressed internal graph error").

Reads keep working; every subsequent write fails until a fresh volume is used. Reproduced twice
(volumes `hydradb-data`, `hydradb-fresh`). `docker restart` (same container instance) is not affected,
so it appears tied to the new instance claiming state written by the previous one.

**Impact / workaround in CaseGraph:** any redeploy that replaces the container bricks the graph.
CaseGraph keeps SQLite as the source of truth and rebuilds HydraDB on boot from a fresh directory
(`deploy/start.sh`, `src/casegraph/workspaces/reindex.py`).

## 2. Admission control rejects large reads with errors that look like transaction conflicts

* `LIMIT` above 100,000 rows: `Neo.TransientError.General.MemoryPoolOutOfMemoryError` —
  `query_result_limit rejected by admission control: actual 150000 exceeds limit 100000`.
* Large result sets under that row limit: `client_cursor_buffer_bytes rejected by admission control:
  actual 69580778 exceeds limit 67108864`.

SelfGraph surfaces both as `TransientError("HydraDB transaction conflict: ...")`, which invites a
retry that can never succeed. Suggestions: a non-transient error class for admission rejections,
and documenting the limits (and whether they are configurable) for single-node deployments.

**Workaround in CaseGraph:** bulk reads are paged with keyset pagination (`id > last`, 10k rows per
page) in `src/casegraph/graph/gateway.py`; on the 609-article MultiHop-RAG graph this took graph
retrieval p50 from 46 s to ~1.5 s.

## 3. No secondary index DDL

`CREATE INDEX` is rejected (`OpenCypher parse error`), so SelfGraph's entity-key lookup scans on every
insert and full-corpus builds grow superlinearly (see `docs/gate0.md`). Doc-level concurrency
(`make build-graph`, `--concurrency 8`) brought the 609-document LLM build to ~25 min.
