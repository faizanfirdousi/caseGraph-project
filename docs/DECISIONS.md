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
