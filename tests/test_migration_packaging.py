"""The SQL migrations must ship with the package, and their absence must be loud."""

from __future__ import annotations

import sqlite3
import tomllib
from pathlib import Path

import pytest

from casegraph.storage.migrations import apply_migrations

ROOT = Path(__file__).resolve().parents[1]


def test_package_data_globs_cover_every_migration_file() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    globs = cfg["tool"]["setuptools"]["package-data"]["casegraph"]
    pkg = ROOT / "src" / "casegraph"
    shipped = {p for g in globs for p in pkg.glob(g)}
    on_disk = set(pkg.glob("storage/migrations/*/*.sql"))
    assert on_disk and on_disk == shipped


def test_missing_migrations_dir_raises_instead_of_creating_an_empty_schema(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "x.sqlite")
    with pytest.raises(RuntimeError, match="no SQL migrations"):
        apply_migrations(conn, tmp_path / "does-not-exist")
