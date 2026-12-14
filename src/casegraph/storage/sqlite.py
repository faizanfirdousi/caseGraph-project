"""Append-only SQLite evidence store (L1). WAL mode."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path
from typing import Any, Self

from casegraph.storage.migrations import WORKSPACE_MIGRATIONS_DIR, apply_migrations

SCHEMA = """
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
  started_at TEXT,
  status TEXT NOT NULL DEFAULT 'completed',
  failed_count INTEGER NOT NULL DEFAULT 0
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
  status TEXT NOT NULL DEFAULT 'unknown',
  failed INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 1,
  cached INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, query_id, system)
);

CREATE TABLE IF NOT EXISTS llm_cache (
  cache_key TEXT PRIMARY KEY,
  response TEXT NOT NULL,
  model TEXT,
  created_at TEXT
);
"""


def document_id_from_url(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def content_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def version_id_for(document_id: str, body_hash: str) -> str:
    return hashlib.sha256(f"{document_id}{body_hash}".encode()).hexdigest()


def claim_key(
    *,
    namespace: str,
    version_id: str,
    subject_norm: str,
    predicate: str,
    value_norm: str,
    quote: str,
) -> str:
    """Stable claim key: sha256(namespace | version_id | norm(subject) | predicate | norm(value) | sha256(quote))."""
    quote_hash = hashlib.sha256(quote.encode("utf-8")).hexdigest()
    material = f"{namespace}|{version_id}|{subject_norm}|{predicate}|{value_norm}|{quote_hash}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class EvidenceStore:
    def __init__(self, path: str | Path, *, check_same_thread: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=check_same_thread)
        self._conn.row_factory = sqlite3.Row
        apply_migrations(self._conn, WORKSPACE_MIGRATIONS_DIR, db_path=self.path)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def execute(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def iter_passage_rows(self, *, corpus: str | None = None) -> list[sqlite3.Row]:
        """All passages joined with their version and document metadata."""
        sql = """
        SELECT p.passage_id, p.version_id, p.ordinal, p.char_start, p.char_end, p.text,
               d.document_id, d.publisher, d.title, d.corpus, dv.published_at
        FROM passages p
        JOIN document_versions dv ON dv.version_id = p.version_id
        JOIN documents d ON d.document_id = dv.document_id
        """
        params: tuple[Any, ...] = ()
        if corpus is not None:
            sql += " WHERE d.corpus = ?"
            params = (corpus,)
        sql += " ORDER BY d.document_id, p.ordinal"
        return self._conn.execute(sql, params).fetchall()

    def origin_by_document(self, *, corpus: str | None = None) -> dict[str, str]:
        """Map derived ``document_id`` -> origin ``document_id`` from dedup clusters."""
        sql = """
        SELECT dc.cluster_id, dc.role, dv.document_id
        FROM dedup_clusters dc
        JOIN document_versions dv ON dv.version_id = dc.version_id
        """
        params: tuple[Any, ...] = ()
        if corpus is not None:
            sql += " JOIN documents d ON d.document_id = dv.document_id WHERE d.corpus = ?"
            params = (corpus,)
        clusters: dict[str, dict[str, str]] = {}
        for cluster_id, role, document_id in self._conn.execute(sql, params):
            clusters.setdefault(cluster_id, {})[role] = document_id
        out: dict[str, str] = {}
        for roles in clusters.values():
            origin = roles.get("origin")
            derived = roles.get("derived")
            if origin and derived and derived != origin:
                out[derived] = origin
        return out
