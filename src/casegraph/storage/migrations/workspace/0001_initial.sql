PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS documents (
  document_id TEXT PRIMARY KEY,
  canonical_url TEXT NOT NULL,
  publisher TEXT,
  title TEXT,
  corpus TEXT NOT NULL CHECK (corpus IN ('bench', 'incident'))
);

CREATE TABLE IF NOT EXISTS document_versions (
  version_id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL REFERENCES documents(document_id),
  content_hash TEXT NOT NULL,
  body TEXT NOT NULL,
  published_at TEXT,
  retrieved_at TEXT,
  supersedes_version TEXT
);

CREATE TABLE IF NOT EXISTS passages (
  passage_id TEXT PRIMARY KEY,
  version_id TEXT NOT NULL REFERENCES document_versions(version_id),
  ordinal INTEGER NOT NULL,
  char_start INTEGER NOT NULL,
  char_end INTEGER NOT NULL,
  text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dedup_clusters (
  cluster_id TEXT NOT NULL,
  version_id TEXT NOT NULL REFERENCES document_versions(version_id),
  role TEXT NOT NULL CHECK (role IN ('origin', 'derived')),
  similarity REAL,
  PRIMARY KEY (cluster_id, version_id)
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
  run_id TEXT PRIMARY KEY,
  version_id TEXT NOT NULL REFERENCES document_versions(version_id),
  profile TEXT NOT NULL,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  model TEXT,
  prompt_version TEXT,
  known_at TEXT,
  started_at TEXT,
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS claims (
  claim_key TEXT PRIMARY KEY,
  version_id TEXT NOT NULL REFERENCES document_versions(version_id),
  run_id TEXT REFERENCES ingestion_runs(run_id),
  subject_id TEXT,
  predicate TEXT NOT NULL,
  slot_type TEXT,
  value_raw TEXT,
  value_norm TEXT,
  attributed_to TEXT,
  quote TEXT,
  char_start INTEGER,
  char_end INTEGER,
  event_time TEXT,
  time_precision TEXT,
  extraction_confidence REAL,
  state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'orphaned'))
);

CREATE TABLE IF NOT EXISTS discrepancies (
  discrepancy_id TEXT PRIMARY KEY,
  claim_key_a TEXT NOT NULL REFERENCES claims(claim_key),
  claim_key_b TEXT NOT NULL REFERENCES claims(claim_key),
  subject_id TEXT,
  predicate TEXT,
  verdict TEXT,
  explanation TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
  review_id TEXT PRIMARY KEY,
  discrepancy_id TEXT NOT NULL REFERENCES discrepancies(discrepancy_id),
  status TEXT NOT NULL CHECK (status IN ('unreviewed', 'confirmed', 'dismissed', 'needs_evidence')),
  note TEXT,
  reviewed_at TEXT
);

CREATE TABLE IF NOT EXISTS eval_runs (
  run_id TEXT PRIMARY KEY,
  git_sha TEXT,
  config_hash TEXT,
  split TEXT,
  started_at TEXT
);

CREATE TABLE IF NOT EXISTS eval_results (
  run_id TEXT NOT NULL REFERENCES eval_runs(run_id),
  query_id TEXT NOT NULL,
  system TEXT NOT NULL,
  retrieved_json TEXT,
  context_hash TEXT,
  answer TEXT,
  correct INTEGER,
  latency_ms REAL,
  cost_usd REAL,
  PRIMARY KEY (run_id, query_id, system)
);

CREATE TABLE IF NOT EXISTS llm_cache (
  cache_key TEXT PRIMARY KEY,
  response TEXT NOT NULL,
  model TEXT,
  created_at TEXT
);
