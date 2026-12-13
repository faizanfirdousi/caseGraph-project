PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS workspaces (
  workspace_id TEXT PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  profile TEXT NOT NULL DEFAULT 'incident' CHECK (profile IN ('incident', 'bench')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived', 'deleted')),
  storage_dir TEXT NOT NULL,
  db_filename TEXT NOT NULL DEFAULT 'evidence.sqlite',
  graph_filename TEXT NOT NULL DEFAULT 'graph.kuzu',
  fictional INTEGER NOT NULL DEFAULT 0,
  notice TEXT NOT NULL DEFAULT '',
  is_default INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  spend_cap_usd REAL,
  spent_usd REAL NOT NULL DEFAULT 0.0
);
