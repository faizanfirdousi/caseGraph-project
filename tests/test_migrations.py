"""A corpus DB whose schema_version is ahead of the shipped code must be a no-op to open.

This pins the Stage-1 risk that a moving `main` adds a migration while the frozen `freeze-v1`
worktree only ships migrations 1-4: `apply_migrations` must neither raise nor downgrade.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from casegraph.storage.migrations import WORKSPACE_MIGRATIONS_DIR
from casegraph.storage.sqlite import EvidenceStore

_MIGRATION_RE = re.compile(r"^(\d+)_")


def _shipped_versions() -> list[int]:
    versions = []
    for sql_file in sorted(WORKSPACE_MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_RE.match(sql_file.name)
        if match:
            versions.append(int(match.group(1)))
    return sorted(versions)


def _schema_versions(db: Path) -> set[int]:
    conn = sqlite3.connect(db)
    try:
        return {int(row[0]) for row in conn.execute("SELECT version FROM schema_version")}
    finally:
        conn.close()


def test_higher_known_schema_version_does_not_raise_or_downgrade(tmp_path: Path) -> None:
    db = tmp_path / "corpus.sqlite"
    shipped = _shipped_versions()
    assert shipped, "expected shipped migrations to exist"
    future = max(shipped) + 1

    # Simulate a DB already migrated by a *newer* build: every shipped version plus one the
    # current code has never heard of.
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE schema_version ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        for ver in [*shipped, future]:
            conn.execute(
                "INSERT INTO schema_version(version, name, applied_at) VALUES (?,?,?)",
                (ver, f"{ver:04d}_x.sql", "2026-01-01T00:00:00+00:00"),
            )
        # Benchmark rows present so the backup guard *would* fire if anything were pending.
        conn.execute("CREATE TABLE documents (document_id TEXT, corpus TEXT)")
        conn.execute("INSERT INTO documents(document_id, corpus) VALUES ('d1', 'bench')")
        conn.commit()
    finally:
        conn.close()

    before = _schema_versions(db)

    # Opening must be a no-op: no exception, no downgrade.
    store = EvidenceStore(db)
    store.close()

    after = _schema_versions(db)
    assert after == before, f"schema_version changed: {sorted(before)} -> {sorted(after)}"
    assert future in after, "a higher-than-known version was dropped"
    assert not list(db.parent.glob(f"{db.name}.pre_v*.bak")), "unexpected migration backup written"


def test_reopening_at_current_schema_is_a_noop(tmp_path: Path) -> None:
    """A second open of an up-to-date DB applies nothing and writes no backup."""
    db = tmp_path / "corpus.sqlite"
    EvidenceStore(db).close()
    before = _schema_versions(db)
    assert before == set(_shipped_versions())

    EvidenceStore(db).close()
    assert _schema_versions(db) == before
    assert not list(db.parent.glob(f"{db.name}.pre_v*.bak")), "unexpected migration backup written"
