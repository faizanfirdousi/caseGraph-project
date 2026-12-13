ALTER TABLE documents ADD COLUMN author TEXT;

CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('ingest', 'reextract', 'rediscrepancy', 'rebuild')),
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'committed', 'failed', 'cancelled')),
  payload_json TEXT NOT NULL,
  done INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  max_llm_calls INTEGER NOT NULL DEFAULT 0,
  llm_calls_used INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS job_items (
  job_id TEXT NOT NULL REFERENCES jobs(job_id),
  item_ref TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'committed', 'failed', 'skipped', 'cancelled')),
  error TEXT,
  version_id TEXT,
  llm_calls INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (job_id, item_ref)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at);
