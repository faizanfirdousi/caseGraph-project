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


def _has_benchmark_data(conn: sqlite3.Connection) -> bool:
    """Return True if the SQLite DB already holds benchmark eval runs or bench corpus rows."""
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if "eval_runs" in tables and int(conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0]) > 0:
        return True
    return (
        "documents" in tables
        and int(conn.execute("SELECT COUNT(*) FROM documents WHERE corpus = 'bench'").fetchone()[0]) > 0
    )


def _backup_sqlite(conn: sqlite3.Connection, db_path: Path, first_pending_ver: int) -> Path:
    bak_path = db_path.with_name(f"{db_path.name}.pre_v{first_pending_ver}.bak")
    if not bak_path.exists():
        bak_conn = sqlite3.connect(bak_path)
        try:
            conn.backup(bak_conn)
        finally:
            bak_conn.close()
    return bak_path


def apply_migrations(
    conn: sqlite3.Connection, migrations_dir: Path, *, db_path: Path | None = None
) -> list[int]:
    """Apply all pending NNNN_*.sql migrations in ascending numeric order."""
    if not any(migrations_dir.glob("*.sql")):
        # A missing migrations directory must never silently yield an empty schema
        # (it did once: the .sql files were not packaged in the wheel).
        raise RuntimeError(f"no SQL migrations found in {migrations_dir}; is the package installed correctly?")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")

    has_sv = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
        ).fetchone()
        is not None
    )
    applied = (
        {int(row[0]) for row in conn.execute("SELECT version FROM schema_version").fetchall()}
        if has_sv
        else set()
    )

    pending: list[tuple[int, str, Path]] = []
    for sql_file in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_RE.match(sql_file.name)
        if not match:
            continue
        ver = int(match.group(1))
        if ver not in applied:
            pending.append((ver, sql_file.name, sql_file))

    pending.sort(key=lambda item: item[0])
    if not pending:
        return []

    if db_path is not None and db_path.exists() and db_path.stat().st_size > 0 and _has_benchmark_data(conn):
        _backup_sqlite(conn, db_path, pending[0][0])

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
