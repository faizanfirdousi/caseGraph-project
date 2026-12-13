"""Lightweight numbered SQLite migrations backed by a `schema_version` table."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS_ROOT = Path(__file__).resolve().parent / "migrations"
WORKSPACE_MIGRATIONS_DIR = MIGRATIONS_ROOT / "workspace"
REGISTRY_MIGRATIONS_DIR = MIGRATIONS_ROOT / "registry"

_MIGRATION_RE = re.compile(r"^(\d+)_(.+)\.sql$")


def apply_migrations(conn: sqlite3.Connection, migrations_dir: Path) -> list[int]:
    """Apply all pending NNNN_*.sql migrations in ascending numeric order."""
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
          version INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          applied_at TEXT NOT NULL
        )
        """
    )
    conn.commit()

    applied = {
        int(row[0]) for row in conn.execute("SELECT version FROM schema_version").fetchall()
    }

    pending: list[tuple[int, str, Path]] = []
    for sql_file in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_RE.match(sql_file.name)
        if not match:
            continue
        ver = int(match.group(1))
        if ver not in applied:
            pending.append((ver, sql_file.name, sql_file))

    pending.sort(key=lambda item: item[0])
    newly_applied: list[int] = []
    for ver, name, sql_file in pending:
        sql_text = sql_file.read_text(encoding="utf-8")
        conn.executescript(sql_text)
        conn.execute(
            "INSERT INTO schema_version(version, name, applied_at) VALUES (?,?,?)",
            (ver, name, datetime.now(UTC).isoformat(timespec="seconds")),
        )
        conn.commit()
        newly_applied.append(ver)
    return newly_applied
