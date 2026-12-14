-- Migration 0005: Track incomplete/errored eval runs and distinguish API failures from abstentions.

ALTER TABLE eval_runs ADD COLUMN status TEXT NOT NULL DEFAULT 'completed';
ALTER TABLE eval_runs ADD COLUMN failed_count INTEGER NOT NULL DEFAULT 0;

ALTER TABLE eval_results ADD COLUMN status TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE eval_results ADD COLUMN failed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE eval_results ADD COLUMN error TEXT;
ALTER TABLE eval_results ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1;
ALTER TABLE eval_results ADD COLUMN cached INTEGER NOT NULL DEFAULT 0;

