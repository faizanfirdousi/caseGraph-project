"""Disk cache for LLM calls. Keyed as specified in the architecture (§4.4)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def cache_key(*parts: str) -> str:
    material = "||".join(parts)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class DiskCache:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root / f"{key}.json"

    def get(self, key: str) -> Any | None:
        path = self._path(key)
        if not path.exists():
            return None
        return json.loads(path.read_text())["response"]

    def set(self, key: str, response: Any, *, model: str | None = None) -> None:
        path = self._path(key)
        payload = (
            json.dumps(
                {
                    "cache_key": key,
                    "response": response,
                    "model": model,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                indent=2,
                default=str,
            )
            + "\n"
        )
        fd, tmp_name = tempfile.mkstemp(prefix=f".{key}.", suffix=".tmp", dir=self.root)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
