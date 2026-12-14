"""Multi-workspace registry, LRU handle manager, and safe export (Phase 1).

Note on concurrency: embedded Kuzu allows only a single writer at a time per graph.
Each ``WorkspaceHandle`` carries an async lock (``graph_lock``) and its underlying
``EvidenceStore`` carries an ``RLock``; ``WorkspaceManager`` bounds open Kuzu
instances with an LRU cache (``CASEGRAPH_MAX_OPEN_WORKSPACES``, default 3) and
closes evicted handles cleanly.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from casegraph.config import (
    BudgetExceededError,
    UnknownModelPriceError,
    load_env,
    require_api_key,
    resolve_default_model,
)
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.storage.migrations import REGISTRY_MIGRATIONS_DIR, apply_migrations
from casegraph.storage.sqlite import EvidenceStore
from casegraph.workspaces.costs import compute_cost_usd

log = logging.getLogger(__name__)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
WORKSPACE_ID_RE = re.compile(r"^[a-f0-9]{32}$")
VALID_PROFILES = frozenset({"incident", "bench"})
VALID_STATUSES = frozenset({"active", "archived", "deleted"})


class WorkspaceError(RuntimeError):
    """Base error for workspace operations."""


class InvalidWorkspaceInputError(WorkspaceError, ValueError):
    """Raised when a slug, workspace_id, profile, or confirmation fails validation."""


class WorkspaceNotFoundError(WorkspaceError, KeyError):
    """Raised when a workspace does not exist or has been soft-deleted."""


class WorkspaceConflictError(WorkspaceError):
    """Raised on duplicate slug or invalid lifecycle transition."""


class WorkspaceArchivedError(WorkspaceConflictError):
    """Raised when attempting to mutate an archived workspace."""


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise InvalidWorkspaceInputError(
            f"Invalid workspace slug {slug!r}; must match ^[a-z0-9][a-z0-9-]{{1,40}}$."
        )
    return slug


def validate_workspace_id(workspace_id: str) -> str:
    if not isinstance(workspace_id, str) or not WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise InvalidWorkspaceInputError(
            f"Invalid workspace_id {workspace_id!r}; expected 32 lowercase hex characters."
        )
    return workspace_id


def slugify_name(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if len(cleaned) < 2:
        cleaned = f"case-{uuid.uuid4().hex[:6]}"
    cleaned = cleaned[:41].rstrip("-")
    if len(cleaned) < 2 or not SLUG_RE.fullmatch(cleaned):
        cleaned = f"case-{uuid.uuid4().hex[:6]}"
    return cleaned


@dataclass(frozen=True)
class WorkspaceMeta:
    workspace_id: str
    slug: str
    name: str
    description: str
    profile: str
    status: str
    storage_dir: Path
    db_filename: str
    graph_filename: str
    fictional: bool
    notice: str
    is_default: bool
    created_at: str
    updated_at: str
    spend_cap_usd: float | None
    spent_usd: float

    @property
    def db_path(self) -> Path:
        return self.storage_dir / self.db_filename

    @property
    def graph_path(self) -> Path:
        return self.storage_dir / self.graph_filename

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "profile": self.profile,
            "status": self.status,
            "fictional": self.fictional,
            "notice": self.notice,
            "is_default": self.is_default,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "spend_cap_usd": self.spend_cap_usd,
            "spent_usd": self.spent_usd,
        }


@dataclass
class WorkspaceHandle:
    meta: WorkspaceMeta
    store: EvidenceStore
    gateway: GraphGateway
    answerer: Answerer
    graph_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    in_use: int = 0

    @property
    def workspace_id(self) -> str:
        return self.meta.workspace_id

    @property
    def fictional(self) -> bool:
        return self.meta.fictional

    @property
    def notice(self) -> str:
        return self.meta.notice


def _relocate(stored: Path, root: Path | None) -> Path:
    """Registry rows store absolute paths; resolve them under ``root`` when the data
    directory has moved (e.g. copied into a container image)."""
    if root is None or stored.exists():
        return stored
    candidate = root / stored.name
    return candidate if candidate.exists() else stored


def _row_to_meta(row: sqlite3.Row, root: Path | None = None) -> WorkspaceMeta:
    return WorkspaceMeta(
        workspace_id=row["workspace_id"],
        slug=row["slug"],
        name=row["name"],
        description=row["description"],
        profile=row["profile"],
        status=row["status"],
        storage_dir=_relocate(Path(row["storage_dir"]), root),
        db_filename=row["db_filename"],
        graph_filename=row["graph_filename"],
        fictional=bool(row["fictional"]),
        notice=row["notice"],
        is_default=bool(row["is_default"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        spend_cap_usd=row["spend_cap_usd"],
        spent_usd=float(row["spent_usd"] or 0.0),
    )


def default_answerer_factory(workspace_dir: Path) -> Answerer:
    """Build an Answerer with explicit credential enforcement (no silent fallback)."""
    load_env()
    allow_demo_stub = os.environ.get("CASEGRAPH_DEMO_MODE", "").lower() == "stub"

    cache = DiskCache(workspace_dir / "llm_cache")
    if allow_demo_stub:
        return Answerer(cache, mode="stub")

    chosen_model = resolve_default_model()
    require_api_key("Workspace Answerer", model=chosen_model)
    return Answerer(cache, model=chosen_model, mode="llm")


class WorkspaceManager:
    """Registry-backed LRU manager for isolated CaseGraph workspaces."""

    def __init__(
        self,
        *,
        registry_path: str | Path = "data/workspaces/registry.sqlite",
        workspaces_root: str | Path = "data/workspaces",
        max_open: int | None = None,
        backend: str | None = None,
        kuzu_buffer_mb: int = 256,
        answerer_factory: Callable[[Path], Answerer] | None = None,
    ) -> None:
        self.registry_path = Path(registry_path)
        self.workspaces_root = Path(workspaces_root)
        env_max = os.environ.get("CASEGRAPH_MAX_OPEN_WORKSPACES")
        raw_max = max_open if max_open is not None else (int(env_max) if env_max else 3)
        self.max_open = max(1, raw_max)
        self.backend = backend or os.environ.get("CASEGRAPH_BACKEND", "kuzu")
        self.kuzu_buffer_mb = kuzu_buffer_mb
        self.answerer_factory = answerer_factory or default_answerer_factory

        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspaces_root.mkdir(parents=True, exist_ok=True)

        self._reg_lock = threading.RLock()
        self._reg_conn = sqlite3.connect(self.registry_path, check_same_thread=False)
        self._reg_conn.row_factory = sqlite3.Row
        apply_migrations(self._reg_conn, REGISTRY_MIGRATIONS_DIR)

        self._handles: OrderedDict[str, WorkspaceHandle] = OrderedDict()
        self._handles_lock = asyncio.Lock()
        self._reserved_spend: dict[str, float] = {}

    def close_registry(self) -> None:
        with self._reg_lock:
            self._reg_conn.close()

    def is_registry_empty(self) -> bool:
        with self._reg_lock:
            row = self._reg_conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()
            return int(row[0]) == 0

    def list_workspaces(self, *, include_archived: bool = False) -> list[WorkspaceMeta]:
        with self._reg_lock:
            if include_archived:
                rows = self._reg_conn.execute(
                    "SELECT * FROM workspaces WHERE status != 'deleted' "
                    "ORDER BY is_default DESC, created_at ASC"
                ).fetchall()
            else:
                rows = self._reg_conn.execute(
                    "SELECT * FROM workspaces WHERE status = 'active' "
                    "ORDER BY is_default DESC, created_at ASC"
                ).fetchall()
        return [_row_to_meta(r, self.workspaces_root) for r in rows]

    def get_metadata(self, workspace_id: str) -> WorkspaceMeta:
        validate_workspace_id(workspace_id)
        with self._reg_lock:
            row = self._reg_conn.execute(
                "SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)
            ).fetchone()
        if not row or row["status"] == "deleted":
            raise WorkspaceNotFoundError(f"Workspace not found: {workspace_id}")
        return _row_to_meta(row, self.workspaces_root)

    def get_by_slug(self, slug: str) -> WorkspaceMeta:
        validate_slug(slug)
        with self._reg_lock:
            row = self._reg_conn.execute(
                "SELECT * FROM workspaces WHERE slug = ? AND status != 'deleted'", (slug,)
            ).fetchone()
        if not row:
            raise WorkspaceNotFoundError(f"Workspace slug not found: {slug}")
        return _row_to_meta(row, self.workspaces_root)

    def default_workspace_id(self) -> str:
        with self._reg_lock:
            row = self._reg_conn.execute(
                "SELECT workspace_id FROM workspaces WHERE status = 'active' "
                "ORDER BY is_default DESC, created_at ASC LIMIT 1"
            ).fetchone()
            if not row:
                row = self._reg_conn.execute(
                    "SELECT workspace_id FROM workspaces WHERE status != 'deleted' "
                    "ORDER BY is_default DESC, created_at ASC LIMIT 1"
                ).fetchone()
        if not row:
            raise WorkspaceNotFoundError("No workspaces registered.")
        return str(row[0])

    def create_workspace(
        self,
        *,
        name: str,
        slug: str | None = None,
        description: str = "",
        profile: str = "incident",
        spend_cap_usd: float | None = None,
        fictional: bool = False,
        notice: str = "CASE WORKSPACE — ATTRIBUTE, NEVER ASSERT",
        is_default: bool = False,
    ) -> WorkspaceMeta:
        clean_name = (name or "").strip()
        if not clean_name:
            raise InvalidWorkspaceInputError("Workspace name must not be empty.")
        if profile not in VALID_PROFILES:
            raise InvalidWorkspaceInputError(
                f"Invalid profile {profile!r}; expected {sorted(VALID_PROFILES)}."
            )
        if spend_cap_usd is not None and spend_cap_usd < 0:
            raise InvalidWorkspaceInputError("spend_cap_usd must be non-negative.")

        if slug is not None:
            clean_slug = validate_slug(slug)
        else:
            base = slugify_name(clean_name)
            clean_slug = base
            with self._reg_lock:
                if self._reg_conn.execute("SELECT 1 FROM workspaces WHERE slug = ?", (clean_slug,)).fetchone():
                    clean_slug = f"{base[:34]}-{uuid.uuid4().hex[:6]}"
                    validate_slug(clean_slug)

        workspace_id = uuid.uuid4().hex
        ws_dir = (self.workspaces_root / workspace_id).resolve()
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "uploads").mkdir(exist_ok=True)
        (ws_dir / "exports").mkdir(exist_ok=True)

        # Initialize an empty migrated L1 evidence database immediately.
        store = EvidenceStore(ws_dir / "evidence.sqlite")
        store.close()

        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self._reg_lock:
            existing = self._reg_conn.execute(
                "SELECT 1 FROM workspaces WHERE slug = ?", (clean_slug,)
            ).fetchone()
            if existing:
                raise WorkspaceConflictError(f"Workspace slug already exists: {clean_slug}")
            self._reg_conn.execute(
                """
                INSERT INTO workspaces(
                  workspace_id, slug, name, description, profile, status,
                  storage_dir, db_filename, graph_filename, fictional, notice,
                  is_default, created_at, updated_at, spend_cap_usd, spent_usd
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    workspace_id,
                    clean_slug,
                    clean_name,
                    description.strip(),
                    profile,
                    "active",
                    str(ws_dir),
                    "evidence.sqlite",
                    "graph.kuzu",
                    int(bool(fictional)),
                    notice,
                    int(bool(is_default)),
                    now,
                    now,
                    spend_cap_usd,
                    0.0,
                ),
            )
            self._reg_conn.commit()
        return self.get_metadata(workspace_id)

    def register_existing_workspace(
        self,
        *,
        existing_dir: str | Path,
        name: str = "Port Meridian (fictional demo)",
        slug: str = "port-meridian-fictional",
        description: str = "Migrated default workspace",
        profile: str = "incident",
        fictional: bool = True,
        notice: str = "FICTIONAL INCIDENT WORKSPACE — SYNTHETIC DATA ONLY",
        is_default: bool = True,
    ) -> WorkspaceMeta:
        """Register an existing legacy workspace directory without copying or modifying its files."""
        validate_slug(slug)
        resolved = Path(existing_dir).resolve()
        resolved.mkdir(parents=True, exist_ok=True)

        if (resolved / "evidence.sqlite").exists():
            db_name = "evidence.sqlite"
        else:
            db_name = "workspace.sqlite"

        if (resolved / "graph.kuzu").exists():
            graph_name = "graph.kuzu"
        else:
            graph_name = "workspace.kuzu"

        workspace_id = uuid.uuid4().hex
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self._reg_lock:
            self._reg_conn.execute(
                """
                INSERT INTO workspaces(
                  workspace_id, slug, name, description, profile, status,
                  storage_dir, db_filename, graph_filename, fictional, notice,
                  is_default, created_at, updated_at, spend_cap_usd, spent_usd
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    workspace_id,
                    slug,
                    name,
                    description,
                    profile,
                    "active",
                    str(resolved),
                    db_name,
                    graph_name,
                    int(bool(fictional)),
                    notice,
                    int(bool(is_default)),
                    now,
                    now,
                    None,
                    0.0,
                ),
            )
            self._reg_conn.commit()
        return self.get_metadata(workspace_id)

    def update_workspace(
        self,
        workspace_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        spend_cap_usd: float | None = None,
        update_spend_cap: bool = False,
    ) -> WorkspaceMeta:
        meta = self.get_metadata(workspace_id)
        if meta.status == "archived":
            raise WorkspaceArchivedError(f"Workspace {workspace_id} is archived and read-only.")
        new_name = meta.name if name is None else name.strip()
        if not new_name:
            raise InvalidWorkspaceInputError("Workspace name must not be empty.")
        new_desc = meta.description if description is None else description.strip()
        new_cap = spend_cap_usd if update_spend_cap else meta.spend_cap_usd
        if new_cap is not None and new_cap < 0:
            raise InvalidWorkspaceInputError("spend_cap_usd must be non-negative.")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self._reg_lock:
            self._reg_conn.execute(
                "UPDATE workspaces SET name = ?, description = ?, spend_cap_usd = ?, updated_at = ? "
                "WHERE workspace_id = ?",
                (new_name, new_desc, new_cap, now, workspace_id),
            )
            self._reg_conn.commit()
        updated = self.get_metadata(workspace_id)
        if workspace_id in self._handles:
            self._handles[workspace_id].meta = updated
        return updated

    def archive_workspace(self, workspace_id: str) -> WorkspaceMeta:
        meta = self.get_metadata(workspace_id)
        if meta.status == "archived":
            return meta
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self._reg_lock:
            self._reg_conn.execute(
                "UPDATE workspaces SET status = 'archived', updated_at = ? WHERE workspace_id = ?",
                (now, workspace_id),
            )
            self._reg_conn.commit()
        updated = self.get_metadata(workspace_id)
        if workspace_id in self._handles:
            self._handles[workspace_id].meta = updated
        return updated

    async def delete_workspace(self, workspace_id: str, *, confirm: str) -> WorkspaceMeta:
        meta = self.get_metadata(workspace_id)
        if confirm != meta.slug:
            raise InvalidWorkspaceInputError(
                f"Deletion confirmation {confirm!r} does not match workspace slug {meta.slug!r}."
            )
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self._reg_lock:
            self._reg_conn.execute(
                "UPDATE workspaces SET status = 'deleted', updated_at = ? WHERE workspace_id = ?",
                (now, workspace_id),
            )
            self._reg_conn.commit()
        await self.evict(workspace_id)
        return WorkspaceMeta(
            **{**meta.__dict__, "status": "deleted", "updated_at": now}
        )

    async def _open_handle(self, meta: WorkspaceMeta) -> WorkspaceHandle:
        store = EvidenceStore(meta.db_path)
        gw = GraphGateway(
            GatewayConfig(
                backend=self.backend,  # type: ignore[arg-type]
                uri=os.environ.get("HYDRADB_URI", "bolt://127.0.0.1:7687"),
                auth_token=os.environ.get("HYDRADB_TOKEN", "local-development-token-32-bytes"),
                namespace=f"ws_{meta.workspace_id[:16]}",
                kuzu_path=str(meta.graph_path),
                kuzu_buffer_mb=self.kuzu_buffer_mb,
                extraction="regex",
            )
        )
        await gw.__aenter__()
        if self.backend == "hydradb":
            # L1 (SQLite) is the source of truth; restore any committed versions the
            # HydraDB namespace lacks (first move off Kuzu, or a lost/replaced volume).
            from casegraph.workspaces.reindex import ensure_graph_populated

            try:
                summary = await ensure_graph_populated(store, gw)
            except Exception:
                await gw.__aexit__(None, None, None)
                store.close()
                raise
            if summary is not None:
                log.info("reindexed workspace %s into HydraDB: %s", meta.workspace_id, summary)
        answerer = self.answerer_factory(meta.storage_dir)
        return WorkspaceHandle(meta=meta, store=store, gateway=gw, answerer=answerer)

    async def _close_handle(self, handle: WorkspaceHandle) -> None:
        async with handle.graph_lock:
            try:
                await handle.gateway.__aexit__(None, None, None)
            finally:
                handle.store.close()

    async def evict(self, workspace_id: str) -> None:
        async with self._handles_lock:
            handle = self._handles.pop(workspace_id, None)
        if handle is not None:
            await self._close_handle(handle)

    async def close_all(self) -> None:
        async with self._handles_lock:
            handles = list(self._handles.values())
            self._handles.clear()
        for h in handles:
            await self._close_handle(h)
        self.close_registry()

    def open_workspace_ids(self) -> list[str]:
        return list(self._handles.keys())

    def enqueue_pending_job(self, workspace_id: str, job_id: str, created_at: str) -> None:
        with self._reg_lock:
            self._reg_conn.execute(
                "INSERT OR IGNORE INTO pending_jobs(workspace_id, job_id, created_at) VALUES (?,?,?)",
                (workspace_id, job_id, created_at),
            )
            self._reg_conn.commit()

    def list_pending_jobs(self) -> list[tuple[str, str]]:
        with self._reg_lock:
            rows = self._reg_conn.execute(
                "SELECT workspace_id, job_id FROM pending_jobs ORDER BY created_at ASC"
            ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def peek_next_pending_job(self) -> tuple[str, str] | None:
        with self._reg_lock:
            row = self._reg_conn.execute(
                "SELECT workspace_id, job_id FROM pending_jobs ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    def remove_pending_job(self, workspace_id: str, job_id: str) -> None:
        with self._reg_lock:
            self._reg_conn.execute(
                "DELETE FROM pending_jobs WHERE workspace_id = ? AND job_id = ?",
                (workspace_id, job_id),
            )
            self._reg_conn.commit()

    def reserve_budget(
        self, workspace_id: str, *, model_name: str, worst_case_usd: float | None
    ) -> float:
        """Enforce spend_cap_usd before an LLM call and reserve worst-case spend."""
        with self._reg_lock:
            row = self._reg_conn.execute(
                "SELECT spend_cap_usd, spent_usd FROM workspaces WHERE workspace_id = ? AND status != 'deleted'",
                (workspace_id,),
            ).fetchone()
            if row is None:
                raise WorkspaceNotFoundError(f"Workspace {workspace_id!r} not found.")
            cap = row["spend_cap_usd"]
            spent = float(row["spent_usd"] or 0.0)
            if cap is None:
                return 0.0
            if worst_case_usd is None:
                log.warning(
                    "Refusing LLM call in capped workspace %s: unknown pricing for model %r",
                    workspace_id,
                    model_name,
                )
                raise UnknownModelPriceError(
                    f"Model {model_name!r} has unknown price; capped workspace ({cap:.4f} USD) refuses to run with silent zero cost."
                )
            reserved = self._reserved_spend.get(workspace_id, 0.0)
            if spent + reserved + float(worst_case_usd) > float(cap) + 1e-12:
                raise BudgetExceededError("budget_exceeded")
            self._reserved_spend[workspace_id] = reserved + float(worst_case_usd)
            return float(worst_case_usd)

    def release_budget(self, workspace_id: str, amount_usd: float) -> None:
        if amount_usd <= 0:
            return
        with self._reg_lock:
            cur = self._reserved_spend.get(workspace_id, 0.0)
            nxt = max(0.0, cur - float(amount_usd))
            if nxt == 0.0:
                self._reserved_spend.pop(workspace_id, None)
            else:
                self._reserved_spend[workspace_id] = nxt

    def record_llm_usage(
        self,
        workspace_id: str,
        store: EvidenceStore,
        *,
        job_id: str | None = None,
        version_id: str | None = None,
        purpose: str,
        model: str,
        in_tokens: int,
        out_tokens: int,
        cost_usd: float | None = None,
        release_reserved: float = 0.0,
    ) -> str:
        """Record a single LLM call in workspace `llm_usage` and update `workspaces.spent_usd` transactionally."""
        computed = cost_usd if cost_usd is not None else compute_cost_usd(model, in_tokens, out_tokens)
        if computed is None:
            log.warning(
                "LLM call cost unknown for model=%r (purpose=%s workspace=%s); stored NULL in llm_usage.",
                model,
                purpose,
                workspace_id,
            )
        call_id = uuid.uuid4().hex
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self._reg_lock:
            store.execute(
                "INSERT INTO llm_usage"
                "(call_id, job_id, version_id, purpose, model, in_tokens, out_tokens, cost_usd, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    call_id,
                    job_id,
                    version_id,
                    purpose,
                    model,
                    max(0, int(in_tokens)),
                    max(0, int(out_tokens)),
                    computed,
                    now,
                ),
            )
            store.commit()
            total_row = store.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM llm_usage WHERE cost_usd IS NOT NULL"
            ).fetchone()
            total_spent = round(float(total_row[0] or 0.0), 8)
            self._reg_conn.execute(
                "UPDATE workspaces SET spent_usd = ?, updated_at = ? WHERE workspace_id = ?",
                (total_spent, now, workspace_id),
            )
            self._reg_conn.commit()
            if release_reserved > 0:
                cur = self._reserved_spend.get(workspace_id, 0.0)
                nxt = max(0.0, cur - float(release_reserved))
                if nxt == 0.0:
                    self._reserved_spend.pop(workspace_id, None)
                else:
                    self._reserved_spend[workspace_id] = nxt
            if workspace_id in self._handles:
                self._handles[workspace_id].meta = self.get_metadata(workspace_id)
        return call_id

    async def _get_locked(self, workspace_id: str) -> WorkspaceHandle:
        meta = self.get_metadata(workspace_id)
        if workspace_id in self._handles:
            handle = self._handles[workspace_id]
            handle.meta = meta
            self._handles.move_to_end(workspace_id)
            return handle

        # Evict least-recently-used idle handle if at capacity.
        to_close: list[WorkspaceHandle] = []
        while len(self._handles) >= self.max_open:
            evict_id = next((wid for wid, h in self._handles.items() if h.in_use == 0), None)
            if evict_id is None:
                # Fallback if all open handles are actively leased: evict oldest anyway after pop
                evict_id, evicted = self._handles.popitem(last=False)
            else:
                evicted = self._handles.pop(evict_id)
            to_close.append(evicted)

        for old in to_close:
            await self._close_handle(old)

        handle = await self._open_handle(meta)
        self._handles[workspace_id] = handle
        return handle

    async def get(self, workspace_id: str) -> WorkspaceHandle:
        async with self._handles_lock:
            return await self._get_locked(workspace_id)

    @asynccontextmanager
    async def lease(self, workspace_id: str) -> AsyncIterator[WorkspaceHandle]:
        async with self._handles_lock:
            handle = await self._get_locked(workspace_id)
            handle.in_use += 1
        try:
            yield handle
        finally:
            handle.in_use = max(0, handle.in_use - 1)

    async def export_zip(self, workspace_id: str) -> tuple[str, bytes]:
        """Build a ZIP archive containing evidence.sqlite and a structured JSON dump."""
        async with self.lease(workspace_id) as handle:
            with tempfile.TemporaryDirectory() as tmp:
                snap_db = Path(tmp) / "evidence.sqlite"
                dst = sqlite3.connect(snap_db)
                with handle.store._lock:
                    handle.store.conn.backup(dst)
                dst.close()

                raw_claims = [
                    dict(r)
                    for r in handle.store.execute(
                        """
                        SELECT c.*, dv.document_id, d.publisher, dv.published_at
                        FROM claims c
                        JOIN document_versions dv ON dv.version_id = c.version_id
                        JOIN documents d ON d.document_id = dv.document_id
                        ORDER BY c.claim_key ASC
                        """
                    ).fetchall()
                ]
                discrepancies = [
                    dict(r)
                    for r in handle.store.execute(
                        """
                        SELECT d.*, COALESCE(r.status, 'unreviewed') AS review_status,
                               r.note AS review_note, r.reviewed_at
                        FROM discrepancies d
                        LEFT JOIN reviews r ON r.discrepancy_id = d.discrepancy_id
                        ORDER BY d.created_at ASC
                        """
                    ).fetchall()
                ]
                rev_by_claim: dict[str, list[str]] = {}
                for disc in discrepancies:
                    st = disc["review_status"]
                    rev_by_claim.setdefault(disc["claim_key_a"], []).append(st)
                    rev_by_claim.setdefault(disc["claim_key_b"], []).append(st)
                claims = []
                for cl in raw_claims:
                    statuses = rev_by_claim.get(cl["claim_key"], [])
                    if not statuses or "unreviewed" in statuses:
                        cl["review_status"] = "unreviewed"
                    else:
                        cl["review_status"] = statuses[0]
                    claims.append(cl)
                reviews = [
                    dict(r)
                    for r in handle.store.execute("SELECT * FROM reviews ORDER BY reviewed_at ASC").fetchall()
                ]

                dump = {
                    "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "workspace": handle.meta.to_dict(),
                    "claims": claims,
                    "discrepancies": discrepancies,
                    "reviews": reviews,
                }

                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.write(snap_db, arcname="evidence.sqlite")
                    zf.writestr("export.json", json.dumps(dump, indent=2) + "\n")

                exports_dir = handle.meta.storage_dir / "exports"
                if exports_dir.exists() or (handle.meta.storage_dir / "evidence.sqlite").exists():
                    exports_dir.mkdir(exist_ok=True)
                    out_name = f"{handle.meta.slug}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.zip"
                    (exports_dir / out_name).write_bytes(buf.getvalue())
                else:
                    out_name = f"{handle.meta.slug}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.zip"

                return out_name, buf.getvalue()
