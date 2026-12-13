-- Migration 0003: Per-call LLM token and USD cost tracking ledger (Phase 2 B1).

CREATE TABLE IF NOT EXISTS llm_usage (
  call_id TEXT PRIMARY KEY,
  job_id TEXT,
  version_id TEXT,
  purpose TEXT NOT NULL,
  model TEXT NOT NULL,
  in_tokens INTEGER NOT NULL DEFAULT 0,
  out_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_job ON llm_usage(job_id);
CREATE INDEX IF NOT EXISTS idx_llm_usage_version ON llm_usage(version_id);
