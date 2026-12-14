"""The UI must be found when casegraph is installed non-editable (site-packages)."""

from __future__ import annotations

from pathlib import Path

import pytest

from casegraph.api import main


def test_env_override_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CASEGRAPH_STATIC_DIR", str(tmp_path))
    assert main.resolve_static_dir() == tmp_path


def test_falls_back_to_working_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CASEGRAPH_STATIC_DIR", raising=False)
    fake_pkg = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "casegraph" / "api" / "main.py"
    fake_pkg.parent.mkdir(parents=True)
    fake_pkg.write_text("")
    (tmp_path / "srv" / "app" / "static").mkdir(parents=True)
    (tmp_path / "srv" / "app" / "static" / "index.html").write_text("<html></html>")
    monkeypatch.setattr(main, "__file__", str(fake_pkg))
    monkeypatch.chdir(tmp_path / "srv")
    assert main.resolve_static_dir() == tmp_path / "srv" / "app" / "static"
