# CaseGraph Product Architecture Decisions (`docs/DECISIONS.md`)

Recorded whenever an implementation detail has multiple valid approaches.

---

## P1-D1: Dual SQLite Migration Sets (Registry vs. Per-Workspace)
- **Decision:** Keep numbered SQL migrations in `src/casegraph/storage/migrations/registry/` (for `registry.sqlite`) and `src/casegraph/storage/migrations/workspace/` (for per-workspace `evidence.sqlite`), tracked in each DB's `schema_version` table via `apply_migrations()`.
- **Alternatives:** Single monolithic `SCHEMA` string in `sqlite.py`, or Alembic.
- **Why:** Alembic adds unnecessary ORM/dependency weight for raw `sqlite3` while numbered SQL files + `schema_version` keep `EvidenceStore` fast, deterministic, dependency-free, and safe to evolve across Phases 2–8 without breaking existing databases.

## P1-D2: Registering `CASEGRAPH_WORKSPACE_DIR` In-Place via `storage_dir` + Filenames
- **Decision:** Store `storage_dir`, `db_filename`, and `graph_filename` on each `workspaces` row (server-generated/resolved only). New workspaces always use `data/workspaces/<workspace_id>/{evidence.sqlite, graph.kuzu, uploads/, exports/}`. When migrating an existing `CASEGRAPH_WORKSPACE_DIR` on an empty registry, detect whether `workspace.sqlite`/`workspace.kuzu` or `evidence.sqlite`/`graph.kuzu` exist there and register it in-place without copying or modifying data.
- **Alternatives:** Copying `workspace.sqlite`/`workspace.kuzu` into `data/workspaces/<id>/` on boot.
- **Why:** Phase 1 explicitly forbids copying or modifying the existing demo workspace's data on migration.

## P1-D3: Embedded Kuzu Single-Writer & Reference-Aware LRU Eviction
- **Decision:** Protect every `WorkspaceHandle` with its own `threading.RLock` and guard LRU eviction in `WorkspaceManager` with a reference count (`_in_use`) + condition/lock so an open Kuzu handle is only closed after active requests finish (or cleanly on eviction when idle). Document that embedded Kuzu allows a single writer at a time per workspace.
- **Alternatives:** Global single lock across all workspaces, or opening/closing Kuzu on every HTTP request.
- **Why:** Reopening Kuzu per request adds ~100–350 ms overhead and risks lock contention; a bounded LRU (`CASEGRAPH_MAX_OPEN_WORKSPACES`, default `3`) caps memory while allowing concurrent work across distinct workspaces.

## P1-D4: Workspace Route Aliases & Read-Only Archived State
- **Decision:** Re-home all reasoning routes under `/workspaces/{workspace_id}/...`, keep unprefixed routes (`/ask`, `/snapshots`, `/diff`, `/discrepancies`, `/discrepancies/{id}/reviews`, `/documents/{version_id}`) as aliases to the active default workspace, reject any access to `deleted` workspaces (`404`), and reject mutating operations (`PATCH`, `POST .../reviews`) on `archived` workspaces (`409`) while keeping reads/export allowed.
- **Alternatives:** Blocking reads on archived workspaces.
- **Why:** Analysts frequently need to read or export archived cases without accidentally adding new mutations to them.

---

## P2-D1: Worker Thread Dispatching onto Main Asyncio Loop + `pending_jobs` Registry Index
- **Decision:** Keep one daemon `threading.Thread` polling `registry.sqlite`'s `pending_jobs` table every ~0.25s, and submit claimed jobs to the API's running asyncio event loop via `asyncio.run_coroutine_threadsafe(..., main_loop)`.
- **Alternatives:** Creating a separate event loop inside the worker thread, or scanning every workspace SQLite file on disk.
- **Why:** `WorkspaceManager` and `WorkspaceHandle` use `asyncio.Lock` + Kuzu connections bound to the FastAPI event loop; dispatching onto that loop avoids cross-loop lock errors while concurrent `asyncio.to_thread` LLM extraction keeps HTTP routes responsive. Polling `pending_jobs` in the registry avoids opening idle workspaces.

## P2-D2: Claim-Pair Adjudication Caching in `llm_cache`
- **Decision:** Cache discrepancy adjudication verdicts in `llm_cache` (via SQLite `llm_cache` table) keyed by `adjudicate-v1 | min(ck_a, ck_b) | max(ck_a, ck_b) | model`.
- **Alternatives:** Storing `compatible` pairs in `discrepancies` or re-calling the LLM on every batch.
- **Why:** Keeps `discrepancies` limited to actionable non-compatible conflicts while guaranteeing repeat batches never re-pay LLM adjudication for already-evaluated compatible pairs.

## P2-D3: `CASEGRAPH_INGEST_ENABLED` Default `false`
- **Decision:** Gate all ingest/job-mutating routes behind `CASEGRAPH_INGEST_ENABLED` (default `false` -> HTTP `403`).
- **Alternatives:** Defaulting `true`.
- **Why:** Prevents accidental or unauthorized credit burn on public deployments; local development sets `CASEGRAPH_INGEST_ENABLED=true`.

## P2-D4: Monotonic Batch `known_at` and HTTP Error Codes for Ingest
- **Decision:** Stamp each job batch with an ISO-8601 UTC `known_at` guaranteed strictly greater than `MAX(known_at)` of previously committed runs (`+1s` floor), and map payload caps (`>50` articles, `>200 KB` body, `>5 MB` upload) to `413`, article schema/ISO-date errors to `422`, reached `spend_cap_usd` to `402`, queued-job limit (`5`) / archived workspace to `409`, and disabled ingest to `403`.
- **Alternatives:** Raw wall-clock `now()` at `timespec="seconds"` or returning generic `400` for all errors.
- **Why:** Rapid successive batches within the same second would otherwise merge into one snapshot; distinct semantic HTTP status codes let the UI surface targeted actionable errors.

## P2-D5: Choice of `pypdf==7.3.1` over `pymupdf`
- **Decision:** Use `pypdf==7.3.1` (pure-Python BSD-3 license) for PDF text extraction in `src/casegraph/ingestion/pdf_extract.py`.
- **Alternatives:** `pymupdf` (MuPDF C++ bindings under AGPL-3.0).
- **Why:** `pypdf` adds zero native C/C++ build dependencies, avoids AGPL-3.0 licensing issues for redistribution/deployment, detects encrypted PDFs natively (`reader.is_encrypted`), and supports per-page extraction with explicit page numbers and continuous document char offsets.
