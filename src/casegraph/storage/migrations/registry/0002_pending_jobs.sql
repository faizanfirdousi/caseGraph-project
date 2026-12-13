CREATE TABLE IF NOT EXISTS pending_jobs (
  workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
  job_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (workspace_id, job_id)
);

CREATE INDEX IF NOT EXISTS idx_pending_jobs_created ON pending_jobs(created_at);
