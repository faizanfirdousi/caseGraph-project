-- Migration 0004: Store 1-based PDF page numbers on passages while preserving continuous char offsets (Phase 2 B3).

ALTER TABLE passages ADD COLUMN page INTEGER;
