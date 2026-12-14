"""CaseGraph FastAPI application with multi-workspace routing and legacy aliases (Phase 1)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import tempfile
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.datastructures import UploadFile
from starlette.routing import Match

from casegraph.config import has_any_api_key, load_env, resolve_default_model
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.ingestion.extract import (
    BudgetExceededError,
    LitellmJSONClient,
    ingest_incident_manifest,
)
from casegraph.ingestion.fictional_seed import fictional_seed_extractions
from casegraph.ingestion.url_fetch import (
    RateLimitExceededError,
    ResolverFn,
    RobotsDisallowedError,
    SlidingWindowRateLimiter,
    SSRFBlockedError,
    URLFetchError,
    default_dns_resolver,
    fetch_url_draft,
)
from casegraph.reasoning.answer import Answerer
from casegraph.reasoning.case_view import case_graph, case_overview, connection_path
from casegraph.reasoning.discrepancy import (
    detect_and_store_discrepancies,
    list_discrepancies,
    record_review,
)
from casegraph.reasoning.incident_ask import ask_incident
from casegraph.reasoning.snapshot import (
    claims_at_snapshot,
    diff_snapshots,
    list_snapshots,
)
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore
from casegraph.workspaces.costs import UnknownModelPriceError, worst_case_call_cost_usd
from casegraph.workspaces.jobs import (
    MAX_UPLOAD_BYTES,
    IngestDisabledError,
    JobNotFoundError,
    JobStateError,
    JobWorker,
    PayloadTooLargeError,
    PayloadValidationError,
    SpendCapExceededError,
    TooManyQueuedJobsError,
    cancel_job,
    enqueue_ingest_job,
    get_job,
    ingest_enabled,
    list_jobs,
    list_workspace_documents,
    parse_uploaded_files,
    preview_ingest,
    recover_interrupted_jobs,
    require_ingest_enabled,
    retry_job,
)
from casegraph.workspaces.manager import (
    InvalidWorkspaceInputError,
    WorkspaceArchivedError,
    WorkspaceConflictError,
    WorkspaceHandle,
    WorkspaceManager,
    WorkspaceNotFoundError,
)


def resolve_static_dir() -> Path:
    """Locate the prebuilt UI.

    ``CASEGRAPH_STATIC_DIR`` wins; otherwise the repo checkout next to the source tree
    (editable installs), then ``app/static`` under the working directory. The last one
    covers a regular ``pip install .``, where this file lives in site-packages.
    """
    env = os.environ.get("CASEGRAPH_STATIC_DIR")
    if env:
        return Path(env)
    for candidate in (
        Path(__file__).resolve().parents[3] / "app" / "static",
        Path.cwd() / "app" / "static",
    ):
        if (candidate / "index.html").exists():
            return candidate
    return Path(__file__).resolve().parents[3] / "app" / "static"


STATIC_DIR = resolve_static_dir()
DEFAULT_MANIFEST = Path(os.environ.get("CASEGRAPH_MANIFEST", "data/incident/manifest.json"))
DEFAULT_SEED_FILE = Path(os.environ.get("CASEGRAPH_SEED_EXTRACTIONS", "data/incident/seed_extractions.json"))
DEFAULT_WORKSPACE = Path(os.environ.get("CASEGRAPH_WORKSPACE_DIR", "data/workspace_fictional"))

# --- Public (rate-limited) mode ---------------------------------------------

STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# State-changing POST routes that remain enabled in public mode: read-only asks plus the
# self-serve flow that lets a visitor start their own case and upload documents. The
# ingest routes keep their own caps (50 articles / 200 KB body / 5 MB upload, spend cap)
# and the fetch/ask routes keep their rate limits, so opening these does not remove
# abuse protection. Everything else (archive, delete, patch, review writes) stays blocked.
PUBLIC_MODE_POST_ALLOW = frozenset(
    {
        "/ask",
        "/workspaces/{workspace_id}/ask",
        "/workspaces",
        "/workspaces/sample",
        "/workspaces/{workspace_id}/ingest/fetch",
        "/workspaces/{workspace_id}/ingest/preview",
        "/workspaces/{workspace_id}/ingest",
        "/workspaces/{workspace_id}/jobs/{job_id}/cancel",
        "/workspaces/{workspace_id}/jobs/{job_id}/retry",
    }
)


def public_mode_enabled() -> bool:
    """Return True only when CASEGRAPH_PUBLIC_MODE is explicitly truthy."""
    return os.environ.get("CASEGRAPH_PUBLIC_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def default_spend_cap_usd() -> float | None:
    """Per-case spend cap applied when a caller does not set one (None = uncapped).

    Public deploys set CASEGRAPH_DEFAULT_SPEND_CAP_USD so a visitor uploading documents
    cannot burn unbounded LLM credit on one case.
    """
    raw = os.environ.get("CASEGRAPH_DEFAULT_SPEND_CAP_USD", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _public_answer_mode(explicit_mode: str | None) -> str:
    """Resolved answer mode for the public-mode precondition (explicit > CASEGRAPH_DEMO_MODE)."""
    if explicit_mode is not None:
        return explicit_mode
    if os.environ.get("CASEGRAPH_DEMO_MODE", "").strip().lower() == "stub":
        return "stub"
    return "llm"


def enforce_public_mode_preconditions(
    *, public: bool, explicit_answer_mode: str | None = None
) -> None:
    """Refuse to start a public (deployed) server unless answers come from a live LLM.

    CASEGRAPH_PUBLIC_MODE is the submission posture, so every answer must be a real
    model answer: stub/extractive mode is refused, and when the app boots its own
    answerer a provider API key must be present. An explicitly injected answerer
    (tests / embedding) carries its own mode, so no key lookup is attempted for it.
    """
    if not public:
        return
    mode = _public_answer_mode(explicit_answer_mode)
    if mode != "llm":
        raise RuntimeError(
            "CASEGRAPH_PUBLIC_MODE=true requires answer_mode=llm; "
            f"refusing to start with answer_mode={mode!r} (unset CASEGRAPH_DEMO_MODE=stub)."
        )
    if explicit_answer_mode is None and not has_any_api_key():
        raise RuntimeError(
            "CASEGRAPH_PUBLIC_MODE=true requires an LLM API key; none found. Refusing to start."
        )


def _matched_route_path(app: FastAPI, scope: Any) -> str | None:
    """Path template of the route matching ``scope`` (routing runs after http middleware)."""
    for route in app.routes:
        matcher = getattr(route, "matches", None)
        if matcher is None:
            continue
        match, _child = matcher(scope)
        if match is Match.FULL:
            return getattr(route, "path", None)
    return None


class AskRequest(BaseModel):
    question: str
    known_at: str | None = None
    as_of: str | None = None


class ReviewRequest(BaseModel):
    status: str
    note: str | None = None


class CreateWorkspaceRequest(BaseModel):
    name: str
    slug: str | None = None
    description: str = ""
    profile: str = "incident"
    spend_cap_usd: float | None = None


class UpdateWorkspaceRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    spend_cap_usd: float | None = None


class FetchURLRequest(BaseModel):
    url: str


class WorkspaceState:
    """Single-workspace state holder kept for backward compatibility with tests."""

    def __init__(
        self,
        *,
        store: EvidenceStore,
        gateway: GraphGateway,
        answerer: Answerer,
        fictional: bool = True,
        notice: str = "FICTIONAL INCIDENT WORKSPACE — SYNTHETIC DATA ONLY",
    ) -> None:
        self.store = store
        self.gateway = gateway
        self.answerer = answerer
        self.fictional = fictional
        self.notice = notice


def _adjudication_fallback(user_prompt: str) -> dict[str, Any]:
    if "Correction:" in user_prompt or "19 shipping containers" in user_prompt:
        return {
            "verdict": "corrected_by_later_statement",
            "explanation": "The later Meridian Port Authority bulletin explicitly revises its earlier 14-container figure to 19.",
        }
    return {
        "verdict": "differs",
        "explanation": "Independent sources report conflicting values for the same subject and predicate.",
    }


class _DemoSeedFallbackLLM:
    model = "fictional-seed-fallback"

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        return _adjudication_fallback(user)


def _select_demo_llm() -> Any:
    chosen_model = resolve_default_model()
    has_key = has_any_api_key()
    allow_demo_stub = os.environ.get("CASEGRAPH_DEMO_MODE", "").lower() == "stub"

    if has_key and not allow_demo_stub:
        return LitellmJSONClient(model=chosen_model), chosen_model, True
    if allow_demo_stub:
        return _DemoSeedFallbackLLM(), chosen_model, False
    return None, chosen_model, False


async def bootstrap_workspace(
    *,
    workspace_dir: Path = DEFAULT_WORKSPACE,
    manifest_path: Path = DEFAULT_MANIFEST,
    seed_path: Path = DEFAULT_SEED_FILE,
    backend: str | None = None,
    answerer_override: Answerer | None = None,
    llm_override: Any = None,
    seed_extractions_override: dict[str, dict[str, Any]] | None = None,
) -> WorkspaceState:
    """Legacy single-workspace bootstrap kept for direct callers/benchmarks."""
    load_env()
    workspace_dir.mkdir(parents=True, exist_ok=True)
    db_path = workspace_dir / "workspace.sqlite"
    kuzu_path = workspace_dir / "workspace.kuzu"
    cache_dir = workspace_dir / "llm_cache"

    chosen_backend = backend or os.environ.get("CASEGRAPH_BACKEND", "kuzu")
    store = EvidenceStore(db_path)
    gw = GraphGateway(
        GatewayConfig(
            backend=chosen_backend,  # type: ignore[arg-type]
            uri=os.environ.get("HYDRADB_URI", "bolt://127.0.0.1:7687"),
            auth_token=os.environ.get("HYDRADB_TOKEN", "local-development-token-32-bytes"),
            namespace=os.environ.get("CASEGRAPH_NAMESPACE", "casegraph_demo"),
            kuzu_path=str(kuzu_path),
            kuzu_buffer_mb=256,
            extraction="regex",
        )
    )
    await gw.__aenter__()

    seed_data = seed_extractions_override
    if seed_data is None and seed_path.exists():
        seed_data = json.loads(seed_path.read_text(encoding="utf-8"))

    auto_llm, chosen_model, has_live_key = _select_demo_llm()
    llm_client = llm_override or auto_llm
    if llm_client is None and seed_data is not None:
        llm_client = _DemoSeedFallbackLLM()

    if manifest_path.exists():
        if seed_data is None and llm_override is None and not has_live_key:
            seed_data = fictional_seed_extractions()
        await ingest_incident_manifest(
            store=store,
            gateway=gw,
            manifest_path=manifest_path,
            llm=llm_client,
            seed_extractions=seed_data,
        )
        if llm_client is not None:
            detect_and_store_discrepancies(store, llm=llm_client)

    cache = DiskCache(cache_dir)
    if answerer_override is not None:
        answerer = answerer_override
    elif has_live_key:
        answerer = Answerer(cache, model=chosen_model, mode="llm")
    else:
        answerer = Answerer(cache, mode="stub")

    manifest_meta = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    return WorkspaceState(
        store=store,
        gateway=gw,
        answerer=answerer,
        fictional=bool(manifest_meta.get("fictional", True)),
        notice=str(manifest_meta.get("label") or "FICTIONAL INCIDENT WORKSPACE — SYNTHETIC DATA ONLY"),
    )


async def bootstrap_manager(
    *,
    registry_path: str | Path | None = None,
    workspaces_root: str | Path | None = None,
    manifest_path: Path = DEFAULT_MANIFEST,
    seed_path: Path = DEFAULT_SEED_FILE,
) -> WorkspaceManager:
    """Create the WorkspaceManager and migrate/seed the default workspace on empty registry."""
    load_env()
    reg_path = Path(registry_path or os.environ.get("CASEGRAPH_REGISTRY_PATH", "data/workspaces/registry.sqlite"))
    ws_root = Path(workspaces_root or os.environ.get("CASEGRAPH_WORKSPACES_DIR", "data/workspaces"))
    manager = WorkspaceManager(registry_path=reg_path, workspaces_root=ws_root)

    if manager.is_registry_empty():
        legacy_env = os.environ.get("CASEGRAPH_WORKSPACE_DIR")
        manifest_meta = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
        notice = str(manifest_meta.get("label") or "FICTIONAL INCIDENT WORKSPACE — SYNTHETIC DATA ONLY")
        fictional = bool(manifest_meta.get("fictional", True))

        if legacy_env:
            meta = manager.register_existing_workspace(
                existing_dir=legacy_env,
                name="Port Meridian (fictional demo)",
                slug="port-meridian-fictional",
                description="Fictional Port Meridian crane collapse fixture",
                fictional=fictional,
                notice=notice,
                is_default=True,
            )
        else:
            meta = manager.create_workspace(
                name="Port Meridian (fictional demo)",
                slug="port-meridian-fictional",
                description="Fictional Port Meridian crane collapse fixture",
                fictional=fictional,
                notice=notice,
                is_default=True,
            )

        # Only seed if the workspace has no committed ingestion runs yet (preserves legacy data).
        if manifest_path.exists():
            async with manager.lease(meta.workspace_id) as handle:
                committed = handle.store.execute(
                    "SELECT COUNT(*) FROM ingestion_runs WHERE status = 'committed'"
                ).fetchone()[0]
                if int(committed) == 0:
                    seed_data = (
                        json.loads(seed_path.read_text(encoding="utf-8"))
                        if seed_path.exists()
                        else None
                    )
                    llm_client, _model, has_live_key = _select_demo_llm()
                    if seed_data is None and not has_live_key:
                        seed_data = fictional_seed_extractions()
                    if llm_client is None and seed_data is not None:
                        llm_client = _DemoSeedFallbackLLM()
                    await ingest_incident_manifest(
                        store=handle.store,
                        gateway=handle.gateway,
                        manifest_path=manifest_path,
                        llm=llm_client,
                        seed_extractions=seed_data,
                        graph_lock=handle.graph_lock,
                    )
                    if llm_client is not None:
                        detect_and_store_discrepancies(handle.store, llm=llm_client)

    return manager


def _map_ws_error(exc: Exception) -> HTTPException:
    if isinstance(exc, WorkspaceNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, WorkspaceArchivedError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, WorkspaceConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, InvalidWorkspaceInputError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def _map_job_error(exc: Exception) -> HTTPException:
    if isinstance(exc, IngestDisabledError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, PayloadTooLargeError):
        return HTTPException(status_code=413, detail=str(exc))
    if isinstance(exc, PayloadValidationError):
        return HTTPException(
            status_code=422,
            detail={"message": str(exc), "item_errors": exc.item_errors},
        )
    if isinstance(exc, (SpendCapExceededError, BudgetExceededError)):
        return HTTPException(status_code=402, detail=f"budget_exceeded: {exc}")
    if isinstance(exc, UnknownModelPriceError):
        return HTTPException(status_code=402, detail=f"unknown_model_price: {exc}")
    if isinstance(exc, (TooManyQueuedJobsError, JobStateError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, JobNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    return _map_ws_error(exc)


async def _parse_ingest_request(request: Request) -> tuple[list[dict[str, Any]], int | None]:
    """Parse either application/json or multipart/form-data file uploads safely."""
    ctype = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in ctype:
        form = await request.form()
        raw_files: list[UploadFile] = []
        for key in ("files", "file"):
            for item in form.getlist(key):
                if isinstance(item, UploadFile):
                    raw_files.append(item)
        if not raw_files:
            raise PayloadValidationError("No uploaded files found under 'files' form field.")

        total_bytes = 0
        file_pairs: list[tuple[str, bytes]] = []
        for up in raw_files:
            chunk = await up.read(MAX_UPLOAD_BYTES + 1)
            if len(chunk) > MAX_UPLOAD_BYTES:
                raise PayloadTooLargeError(
                    f"Uploaded file exceeds 5 MB cap ({MAX_UPLOAD_BYTES} bytes)."
                )
            total_bytes += len(chunk)
            if total_bytes > MAX_UPLOAD_BYTES:
                raise PayloadTooLargeError(
                    f"Total upload size exceeds 5 MB cap ({MAX_UPLOAD_BYTES} bytes)."
                )
            file_pairs.append((up.filename or "upload.txt", chunk))

        meta_by_name: dict[str, dict[str, Any]] = {}
        raw_meta = form.get("metadata_json") or form.get("meta_json")
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                loaded_meta = json.loads(raw_meta)
                if isinstance(loaded_meta, dict):
                    meta_by_name = {
                        Path(str(k)).name: v for k, v in loaded_meta.items() if isinstance(v, dict)
                    }
            except json.JSONDecodeError as exc:
                raise PayloadValidationError(f"Invalid metadata_json: {exc}") from exc

        defaults: dict[str, Any] = {}
        for fld in ("title", "publisher", "published_at", "canonical_url", "author"):
            val = form.get(fld)
            if isinstance(val, str) and val.strip():
                defaults[fld] = val.strip()

        raw_cap = form.get("max_llm_calls")
        cap = int(raw_cap) if isinstance(raw_cap, str) and raw_cap.strip().isdigit() else None
        articles = parse_uploaded_files(
            file_pairs, metadata_by_name=meta_by_name, defaults=defaults
        )
        return articles, cap

    raw_body = await request.body()
    if len(raw_body) > MAX_UPLOAD_BYTES * 3:
        raise PayloadTooLargeError("Request JSON body exceeds payload size limit.")
    try:
        payload = json.loads(raw_body.decode("utf-8") if raw_body else "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PayloadValidationError(f"Invalid JSON request body: {exc}") from exc

    if not isinstance(payload, dict) or "articles" not in payload:
        raise PayloadValidationError("JSON body must be an object containing 'articles'.")
    articles = payload["articles"]
    max_calls = payload.get("max_llm_calls")
    return articles, int(max_calls) if isinstance(max_calls, int) else None


def _claim_review_map(store: EvidenceStore) -> dict[str, str]:
    rows = store.execute(
        """
        SELECT d.claim_key_a, d.claim_key_b, COALESCE(r.status, 'unreviewed') AS status
        FROM discrepancies d
        LEFT JOIN reviews r ON r.discrepancy_id = d.discrepancy_id
        """
    ).fetchall()
    by_claim: dict[str, list[str]] = {}
    for row in rows:
        st = row["status"]
        by_claim.setdefault(row["claim_key_a"], []).append(st)
        by_claim.setdefault(row["claim_key_b"], []).append(st)
    out: dict[str, str] = {}
    for ck, statuses in by_claim.items():
        out[ck] = "unreviewed" if "unreviewed" in statuses else statuses[0]
    return out


class _StaticStateManagerAdapter:
    """Thin adapter exposing a WorkspaceState via the WorkspaceManager interface for legacy tests."""

    def __init__(self, state: WorkspaceState, tmp_dir: Path) -> None:
        self._state = state
        self._tmp_dir = tmp_dir
        self._ws_id = uuid.uuid4().hex
        self._inner = WorkspaceManager(
            registry_path=tmp_dir / "reg.sqlite",
            workspaces_root=tmp_dir / "ws",
            answerer_factory=lambda _p: state.answerer,
        )
        meta = self._inner.register_existing_workspace(
            existing_dir=tmp_dir / "legacy",
            name="Port Meridian (fictional demo)",
            slug="port-meridian-fictional",
            fictional=state.fictional,
            notice=state.notice,
            is_default=True,
        )
        self._ws_id = meta.workspace_id
        self._handle = WorkspaceHandle(
            meta=meta,
            store=state.store,
            gateway=state.gateway,
            answerer=state.answerer,
        )

    @property
    def max_open(self) -> int:
        return self._inner.max_open

    def open_workspace_ids(self) -> list[str]:
        return [self._ws_id] + self._inner.open_workspace_ids()

    def list_workspaces(self, *, include_archived: bool = False):
        return self._inner.list_workspaces(include_archived=include_archived)

    def default_workspace_id(self) -> str:
        return self._ws_id

    def get_metadata(self, workspace_id: str):
        return self._inner.get_metadata(workspace_id)

    def create_workspace(self, **kwargs):
        return self._inner.create_workspace(**kwargs)

    def update_workspace(self, workspace_id: str, **kwargs):
        meta = self._inner.update_workspace(workspace_id, **kwargs)
        if workspace_id == self._ws_id:
            self._handle.meta = meta
        return meta

    def archive_workspace(self, workspace_id: str):
        meta = self._inner.archive_workspace(workspace_id)
        if workspace_id == self._ws_id:
            self._handle.meta = meta
        return meta

    async def delete_workspace(self, workspace_id: str, *, confirm: str):
        return await self._inner.delete_workspace(workspace_id, confirm=confirm)

    @asynccontextmanager
    async def lease(self, workspace_id: str):
        if workspace_id == self._ws_id:
            self._handle.meta = self._inner.get_metadata(workspace_id)
            yield self._handle
            return
        async with self._inner.lease(workspace_id) as handle:
            yield handle

    async def export_zip(self, workspace_id: str):
        return await self._inner.export_zip(workspace_id)

    async def close_all(self) -> None:
        # Do not close caller-owned state.store / state.gateway.
        await self._inner.close_all()


def client_ip_for_rate_limit(request: Request) -> str:
    """Resolve real client IP for rate limiting, trusting X-Forwarded-For only from CASEGRAPH_TRUSTED_PROXIES."""
    peer = (request.client.host if request.client else "") or "unknown"
    raw_trusted = os.environ.get("CASEGRAPH_TRUSTED_PROXIES", "").strip()
    if not raw_trusted or peer == "unknown":
        return peer
    try:
        peer_ip = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        return peer

    trusted_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw_trusted.split(","):
        tok = entry.strip()
        if not tok:
            continue
        try:
            trusted_nets.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            continue

    def _is_trusted(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return any(ip_obj in net for net in trusted_nets)

    if not _is_trusted(peer_ip):
        return peer

    xff = request.headers.get("x-forwarded-for", "").strip()
    if not xff:
        return peer
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    valid_ips: list[str] = []
    for hop in reversed(hops):
        try:
            hop_ip = ipaddress.ip_address(hop.split("%", 1)[0])
        except ValueError:
            continue
        valid_ips.append(str(hop_ip))
        if not _is_trusted(hop_ip):
            return str(hop_ip)
    return valid_ips[-1] if valid_ips else peer


def create_app(
    state: WorkspaceState | None = None,
    manager: WorkspaceManager | None = None,
    llm_factory: Callable[[], Any] | None = None,
    url_resolver: ResolverFn | None = None,
    url_transport: Any | None = None,
    fetch_rate_limit: int = 10,
    public_mode: bool | None = None,
    ask_rate_limit: int = 30,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if manager is not None:
            app.state.ws_manager = manager
            worker = None
            if hasattr(manager, "peek_next_pending_job"):
                await recover_interrupted_jobs(manager)
                worker = JobWorker(manager, llm_factory=llm_factory)
                worker.start(asyncio.get_running_loop())
            app.state.job_worker = worker
            try:
                yield
            finally:
                if worker is not None:
                    await asyncio.to_thread(worker.stop)
            return
        if state is not None:
            with tempfile.TemporaryDirectory() as tmp:
                adapter = _StaticStateManagerAdapter(state, Path(tmp))
                app.state.ws_manager = adapter
                app.state.job_worker = None
                try:
                    yield
                finally:
                    await adapter.close_all()
            return
        mgr = await bootstrap_manager()
        app.state.ws_manager = mgr
        await recover_interrupted_jobs(mgr)
        worker = JobWorker(mgr, llm_factory=llm_factory)
        worker.start(asyncio.get_running_loop())
        app.state.job_worker = worker
        try:
            yield
        finally:
            await asyncio.to_thread(worker.stop)
            await mgr.close_all()

    app = FastAPI(title="CaseGraph Workspace API", version="0.2.0", lifespan=lifespan)
    fetch_limiter = SlidingWindowRateLimiter(max_requests=fetch_rate_limit, window_seconds=60.0)
    ask_limiter = SlidingWindowRateLimiter(max_requests=ask_rate_limit, window_seconds=60.0)
    public = public_mode_enabled() if public_mode is None else bool(public_mode)
    explicit_answer_mode = state.answerer.mode if state is not None else None
    enforce_public_mode_preconditions(public=public, explicit_answer_mode=explicit_answer_mode)

    if public:
        @app.middleware("http")
        async def public_mode_middleware(request: Request, call_next: Any) -> Any:
            # Public server: reject every state-changing route except the allow-listed
            # asks and the self-serve case-create/upload flow. Routing has not run yet,
            # so match manually.
            if request.method in STATE_CHANGING_METHODS:
                template = _matched_route_path(app, request.scope)
                if template not in PUBLIC_MODE_POST_ALLOW:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "detail": (
                                "This route is disabled (CASEGRAPH_PUBLIC_MODE): "
                                "state-changing routes are not open on this server."
                            )
                        },
                    )
            return await call_next(request)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Any:
        resp = await call_next(request)
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        return resp

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _mgr() -> Any:
        return app.state.ws_manager

    @app.get("/", response_class=HTMLResponse)
    def index() -> Any:
        page = STATIC_DIR / "index.html"
        if page.exists():
            return FileResponse(page)
        return HTMLResponse("<h1>CaseGraph API</h1><p>Static UI missing.</p>")

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        mgr = _mgr()
        default_id = mgr.default_workspace_id()
        async with mgr.lease(default_id) as ws:
            snaps = list_snapshots(ws.store)
            discs = list_discrepancies(ws.store)
            all_ws = mgr.list_workspaces(include_archived=True)
            return {
                "status": "ok",
                "fictional": ws.fictional,
                "notice": ws.notice,
                "backend": ws.gateway.backend,
                "answer_mode": ws.answerer.mode,
                "answer_model": ws.answerer.model,
                "snapshots": len(snaps),
                "discrepancies": len(discs),
                "default_workspace_id": default_id,
                "workspaces": len(all_ws),
                "open_workspaces": len(mgr.open_workspace_ids()),
                "max_open_workspaces": mgr.max_open,
                "ingest_enabled": ingest_enabled(),
                "public_mode": public,
            }

    # --- Workspace CRUD & Lifecycle ---

    @app.get("/workspaces")
    def api_list_workspaces(include_archived: bool = False) -> dict[str, Any]:
        mgr = _mgr()
        items = [m.to_dict() for m in mgr.list_workspaces(include_archived=include_archived)]
        return {"workspaces": items, "default_workspace_id": mgr.default_workspace_id()}

    @app.post("/workspaces", status_code=201)
    def api_create_workspace(req: CreateWorkspaceRequest) -> dict[str, Any]:
        mgr = _mgr()
        try:
            meta = mgr.create_workspace(
                name=req.name,
                slug=req.slug,
                description=req.description,
                profile=req.profile,
                spend_cap_usd=(
                    req.spend_cap_usd if req.spend_cap_usd is not None else default_spend_cap_usd()
                ),
            )
            return meta.to_dict()
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    @app.post("/workspaces/sample", status_code=202)
    async def api_create_sample_workspace() -> dict[str, Any]:
        mgr = _mgr()
        try:
            require_ingest_enabled()
            if not DEFAULT_MANIFEST.exists():
                raise HTTPException(status_code=404, detail="Sample manifest not found.")
            manifest = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
            articles = manifest.get("articles", [])
            suffix = uuid.uuid4().hex[:6]
            meta = mgr.create_workspace(
                name=f"Port Meridian sample ({suffix})",
                description="Fictional Port Meridian crane collapse sample case",
                profile="incident",
                fictional=bool(manifest.get("fictional", True)),
                notice=str(
                    manifest.get("label") or "FICTIONAL INCIDENT WORKSPACE — SYNTHETIC DATA ONLY"
                ),
                spend_cap_usd=default_spend_cap_usd(),
            )
            async with mgr.lease(meta.workspace_id) as ws:
                job_id = enqueue_ingest_job(mgr, ws, articles)
            worker = getattr(app.state, "job_worker", None)
            if worker is not None:
                worker.wake()
            return {"workspace": meta.to_dict(), "job_id": job_id, "status": "queued"}
        except HTTPException:
            raise
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.get("/workspaces/{workspace_id}")
    def api_get_workspace(workspace_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            return mgr.get_metadata(workspace_id).to_dict()
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    @app.patch("/workspaces/{workspace_id}")
    def api_update_workspace(workspace_id: str, req: UpdateWorkspaceRequest) -> dict[str, Any]:
        mgr = _mgr()
        try:
            meta = mgr.update_workspace(
                workspace_id,
                name=req.name,
                description=req.description,
                spend_cap_usd=req.spend_cap_usd,
                update_spend_cap="spend_cap_usd" in req.model_fields_set,
            )
            return meta.to_dict()
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    @app.post("/workspaces/{workspace_id}/archive")
    def api_archive_workspace(workspace_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            return mgr.archive_workspace(workspace_id).to_dict()
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    @app.delete("/workspaces/{workspace_id}")
    async def api_delete_workspace(
        workspace_id: str,
        confirm: str = Query(..., description="Must equal the workspace slug"),
    ) -> dict[str, Any]:
        mgr = _mgr()
        try:
            meta = await mgr.delete_workspace(workspace_id, confirm=confirm)
            return meta.to_dict()
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    @app.get("/workspaces/{workspace_id}/export")
    async def api_export_workspace(workspace_id: str) -> Response:
        mgr = _mgr()
        try:
            filename, payload = await mgr.export_zip(workspace_id)
        except Exception as exc:
            raise _map_ws_error(exc) from exc
        return Response(
            content=payload,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # --- Workspace-scoped Reasoning Helpers ---

    async def _do_ask(
        workspace_id: str, req: AskRequest, request: Request | None = None
    ) -> dict[str, Any]:
        if not req.question.strip():
            raise HTTPException(status_code=400, detail="question must not be empty")
        if public and request is not None:
            try:
                ask_limiter.check_and_record(client_ip_for_rate_limit(request))
            except RateLimitExceededError as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                def _before_ask(
                    _purpose: str, model_name: str, system_prompt: str, user_prompt: str
                ) -> float:
                    if not hasattr(mgr, "reserve_budget"):
                        return 0.0
                    wc = worst_case_call_cost_usd(
                        model_name, system_prompt, user_prompt, max_out_tokens=2048
                    )
                    return mgr.reserve_budget(workspace_id, model_name=model_name, worst_case_usd=wc)

                def _on_ask_usage(
                    purpose: str,
                    version_id: str | None,
                    model_name: str,
                    in_tok: int,
                    out_tok: int,
                    res_tok: Any,
                    reported_cost: float | None,
                ) -> None:
                    if not hasattr(mgr, "record_llm_usage"):
                        return
                    mgr.record_llm_usage(
                        workspace_id,
                        ws.store,
                        job_id=None,
                        version_id=version_id,
                        purpose=purpose,
                        model=model_name,
                        in_tokens=in_tok,
                        out_tokens=out_tok,
                        cost_usd=reported_cost,
                        release_reserved=float(res_tok or 0.0),
                    )

                def _on_ask_abort(res_tok: Any) -> None:
                    if hasattr(mgr, "release_budget"):
                        mgr.release_budget(workspace_id, float(res_tok or 0.0))

                async with ws.graph_lock:
                    result = await ask_incident(
                        store=ws.store,
                        gateway=ws.gateway,
                        answerer=ws.answerer,
                        question=req.question.strip(),
                        known_at=req.known_at,
                        as_of=req.as_of,
                        before_llm_call=_before_ask,
                        on_llm_usage=_on_ask_usage,
                        on_llm_abort=_on_ask_abort,
                    )
                result["workspace_id"] = ws.workspace_id
                result["fictional"] = ws.fictional
                result["notice"] = ws.notice
                return result
        except Exception as exc:
            if isinstance(exc, HTTPException):
                raise
            if isinstance(exc, (BudgetExceededError, UnknownModelPriceError)):
                raise _map_job_error(exc) from exc
            raise _map_ws_error(exc) from exc

    async def _do_snapshots(workspace_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                items = [
                    {
                        "known_at": s.known_at,
                        "profile": s.profile,
                        "n_documents": s.n_documents,
                        "n_claims": s.n_claims,
                        "pub_min": s.pub_min,
                        "pub_max": s.pub_max,
                    }
                    for s in list_snapshots(ws.store)
                ]
                return {
                    "workspace_id": ws.workspace_id,
                    "fictional": ws.fictional,
                    "notice": ws.notice,
                    "snapshots": items,
                }
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    async def _do_snapshot_claims(
        workspace_id: str, known_at: str, as_of: str | None = None
    ) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                claims = claims_at_snapshot(ws.store, known_at, as_of=as_of)
                rev_map = _claim_review_map(ws.store)
                return {
                    "workspace_id": ws.workspace_id,
                    "fictional": ws.fictional,
                    "known_at": known_at,
                    "claims": [
                        {
                            "claim_key": c.claim_key,
                            "subject_id": c.subject_id,
                            "predicate": c.predicate,
                            "slot_type": c.slot_type,
                            "value_raw": c.value_raw,
                            "value_norm": c.value_norm,
                            "attributed_to": c.attributed_to or c.publisher,
                            "review_status": rev_map.get(c.claim_key, "unreviewed"),
                            "quote": c.quote,
                            "publisher": c.publisher,
                            "published_at": c.published_at,
                            "event_time": c.event_time,
                            "time_precision": c.time_precision,
                            "time_degraded": c.time_degraded,
                        }
                        for c in claims
                    ],
                }
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    async def _do_diff(workspace_id: str, since: str, until: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                d = await diff_snapshots(ws.store, since, until)
                rev_map = _claim_review_map(ws.store)
                return {
                    "workspace_id": ws.workspace_id,
                    "fictional": ws.fictional,
                    "since": d.since,
                    "until": d.until,
                    "added": [
                        {
                            "claim_key": c.claim_key,
                            "subject_id": c.subject_id,
                            "predicate": c.predicate,
                            "value_raw": c.value_raw,
                            "publisher": c.publisher,
                            "attributed_to": c.attributed_to or c.publisher,
                            "review_status": rev_map.get(c.claim_key, "unreviewed"),
                            "quote": c.quote,
                        }
                        for c in d.added
                    ],
                    "revised": [
                        {
                            "old": {
                                "claim_key": o.claim_key,
                                "value_raw": o.value_raw,
                                "attributed_to": o.attributed_to or o.publisher,
                                "review_status": rev_map.get(o.claim_key, "unreviewed"),
                                "quote": o.quote,
                            },
                            "new": {
                                "claim_key": n.claim_key,
                                "value_raw": n.value_raw,
                                "attributed_to": n.attributed_to or n.publisher,
                                "review_status": rev_map.get(n.claim_key, "unreviewed"),
                                "quote": n.quote,
                            },
                        }
                        for o, n in d.revised
                    ],
                    "retired": [
                        {
                            "claim_key": c.claim_key,
                            "subject_id": c.subject_id,
                            "predicate": c.predicate,
                            "value_raw": c.value_raw,
                            "attributed_to": c.attributed_to or c.publisher,
                            "review_status": rev_map.get(c.claim_key, "unreviewed"),
                        }
                        for c in d.retired
                    ],
                    "cross_check_warnings": d.cross_check_warnings,
                }
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    async def _do_discrepancies(workspace_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                items = [
                    {
                        "discrepancy_id": d.discrepancy_id,
                        "subject_id": d.subject_id,
                        "predicate": d.predicate,
                        "verdict": d.verdict,
                        "explanation": d.explanation,
                        "review_status": d.review_status,
                        "note": d.note,
                        "created_at": d.created_at,
                        "claim_a": d.claim_a,
                        "claim_b": d.claim_b,
                    }
                    for d in list_discrepancies(ws.store)
                ]
                return {
                    "workspace_id": ws.workspace_id,
                    "fictional": ws.fictional,
                    "notice": ws.notice,
                    "discrepancies": items,
                }
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    async def _do_review(
        workspace_id: str, discrepancy_id: str, req: ReviewRequest
    ) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                if ws.meta.status == "archived":
                    raise WorkspaceArchivedError(f"Workspace {workspace_id} is archived and read-only.")
                return record_review(
                    ws.store, discrepancy_id=discrepancy_id, status=req.status, note=req.note
                )
        except KeyError as exc:
            if isinstance(exc, WorkspaceNotFoundError):
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            if isinstance(exc, InvalidWorkspaceInputError):
                raise _map_ws_error(exc) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    def _load_version_claims(store: EvidenceStore, version_id: str, fallback_publisher: str | None) -> list[dict[str, Any]]:
        rev_map = _claim_review_map(store)
        passages = store.execute(
            "SELECT char_start, char_end, page FROM passages WHERE version_id = ? ORDER BY ordinal ASC",
            (version_id,),
        ).fetchall()
        claims: list[dict[str, Any]] = []
        for c in store.execute(
            "SELECT claim_key, subject_id, predicate, slot_type, value_raw, value_norm, "
            "attributed_to, quote, char_start, char_end, event_time, time_precision, extraction_confidence "
            "FROM claims WHERE version_id = ? AND state = 'active' "
            "ORDER BY COALESCE(char_start, 0) ASC, claim_key ASC",
            (version_id,),
        ).fetchall():
            item = dict(c)
            item["attributed_to"] = item.get("attributed_to") or fallback_publisher
            item["review_status"] = rev_map.get(item["claim_key"], "unreviewed")
            cs = item.get("char_start")
            page_num = None
            if cs is not None:
                for p in passages:
                    if p["page"] is not None and int(p["char_start"]) <= int(cs) <= int(p["char_end"]):
                        page_num = int(p["page"])
                        break
            item["page"] = page_num
            claims.append(item)
        return claims

    async def _do_document(workspace_id: str, version_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                row = ws.store.execute(
                    """
                    SELECT dv.version_id, dv.document_id, dv.body, dv.published_at, dv.retrieved_at,
                           dv.supersedes_version, d.canonical_url, d.publisher, d.title, d.author,
                           dc.role AS dedup_role, dc.cluster_id,
                           (
                             SELECT ir.known_at FROM ingestion_runs ir
                             WHERE ir.version_id = dv.version_id AND ir.status = 'committed'
                             ORDER BY ir.finished_at DESC, ir.rowid DESC LIMIT 1
                           ) AS known_at
                    FROM document_versions dv
                    JOIN documents d ON d.document_id = dv.document_id
                    LEFT JOIN dedup_clusters dc ON dc.version_id = dv.version_id
                    WHERE dv.version_id = ?
                    """,
                    (version_id,),
                ).fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="document version not found")

                doc_dict = dict(row)
                doc_dict["dedup_role"] = doc_dict.get("dedup_role") or "unclustered"
                doc_dict["origin_version_id"] = None
                doc_dict["origin_title"] = None
                doc_dict["origin_publisher"] = None
                if doc_dict["dedup_role"] == "derived" and doc_dict.get("cluster_id"):
                    orig = ws.store.execute(
                        """
                        SELECT dv.version_id, d.title, d.publisher
                        FROM dedup_clusters dc
                        JOIN document_versions dv ON dv.version_id = dc.version_id
                        JOIN documents d ON d.document_id = dv.document_id
                        WHERE dc.cluster_id = ? AND dc.role = 'origin'
                        LIMIT 1
                        """,
                        (doc_dict["cluster_id"],),
                    ).fetchone()
                    if orig:
                        doc_dict["origin_version_id"] = orig["version_id"]
                        doc_dict["origin_title"] = orig["title"]
                        doc_dict["origin_publisher"] = orig["publisher"]

                versions = [
                    dict(v)
                    for v in ws.store.execute(
                        """
                        SELECT dv.version_id, dv.published_at, dv.retrieved_at, dv.supersedes_version,
                               (
                                 SELECT ir.known_at FROM ingestion_runs ir
                                 WHERE ir.version_id = dv.version_id AND ir.status = 'committed'
                                 ORDER BY ir.finished_at DESC, ir.rowid DESC LIMIT 1
                               ) AS known_at
                        FROM document_versions dv
                        WHERE dv.document_id = ?
                        ORDER BY dv.rowid ASC
                        """,
                        (doc_dict["document_id"],),
                    ).fetchall()
                ]
                claims = _load_version_claims(ws.store, version_id, doc_dict.get("publisher"))
                return {
                    "workspace_id": ws.workspace_id,
                    "fictional": ws.fictional,
                    "document": doc_dict,
                    "versions": versions,
                    "claims": claims,
                }
        except HTTPException:
            raise
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    async def _do_document_claims(workspace_id: str, version_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                row = ws.store.execute(
                    "SELECT d.publisher FROM document_versions dv "
                    "JOIN documents d ON d.document_id = dv.document_id WHERE dv.version_id = ?",
                    (version_id,),
                ).fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="document version not found")
                return {
                    "workspace_id": ws.workspace_id,
                    "version_id": version_id,
                    "claims": _load_version_claims(ws.store, version_id, row["publisher"]),
                }
        except HTTPException:
            raise
        except Exception as exc:
            raise _map_ws_error(exc) from exc

    # --- Prefixed Workspace Routes ---

    @app.post("/workspaces/{workspace_id}/ask")
    async def ws_ask(workspace_id: str, req: AskRequest, request: Request) -> dict[str, Any]:
        return await _do_ask(workspace_id, req, request)

    @app.get("/workspaces/{workspace_id}/snapshots")
    async def ws_snapshots(workspace_id: str) -> dict[str, Any]:
        return await _do_snapshots(workspace_id)

    @app.get("/workspaces/{workspace_id}/snapshots/{known_at}/claims")
    async def ws_snapshot_claims(
        workspace_id: str, known_at: str, as_of: str | None = None
    ) -> dict[str, Any]:
        return await _do_snapshot_claims(workspace_id, known_at, as_of=as_of)

    @app.get("/workspaces/{workspace_id}/diff")
    async def ws_diff(workspace_id: str, since: str, until: str) -> dict[str, Any]:
        return await _do_diff(workspace_id, since, until)

    @app.get("/workspaces/{workspace_id}/discrepancies")
    async def ws_discrepancies(workspace_id: str) -> dict[str, Any]:
        return await _do_discrepancies(workspace_id)

    async def _do_case_view(workspace_id: str, fn: Any, *args: Any) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                async with ws.graph_lock:
                    result = await fn(ws.store, ws.gateway, *args)
                result["workspace_id"] = ws.workspace_id
                result["fictional"] = ws.fictional
                return result
        except HTTPException:
            raise
        except Exception as exc:
            if type(exc).__name__ == "NotFoundError":
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise _map_ws_error(exc) from exc

    @app.get("/workspaces/{workspace_id}/overview")
    async def ws_overview(workspace_id: str) -> dict[str, Any]:
        """Deterministic case findings: contradictions, changed facts, single-source links."""
        return await _do_case_view(workspace_id, case_overview)

    @app.get("/workspaces/{workspace_id}/graph")
    async def ws_graph(workspace_id: str) -> dict[str, Any]:
        """Entity graph with evidence-backed edges and first-known times."""
        return await _do_case_view(workspace_id, case_graph)

    @app.get("/workspaces/{workspace_id}/graph/path")
    async def ws_graph_path(workspace_id: str, src: str, dst: str) -> dict[str, Any]:
        """Shortest evidence-backed connection between two entities."""
        if not src.strip() or not dst.strip() or src == dst:
            raise HTTPException(status_code=422, detail="pick two different entities")
        return await _do_case_view(workspace_id, connection_path, src.strip(), dst.strip())

    @app.post("/workspaces/{workspace_id}/discrepancies/{discrepancy_id}/reviews")
    async def ws_review_discrepancy(
        workspace_id: str, discrepancy_id: str, req: ReviewRequest
    ) -> dict[str, Any]:
        return await _do_review(workspace_id, discrepancy_id, req)

    @app.post("/workspaces/{workspace_id}/ingest/fetch")
    async def ws_ingest_fetch(
        workspace_id: str, req: FetchURLRequest, request: Request
    ) -> dict[str, Any]:
        mgr = _mgr()
        try:
            require_ingest_enabled()
            meta = mgr.get_metadata(workspace_id)
            if meta.status == "archived":
                raise WorkspaceArchivedError(f"Workspace {workspace_id} is archived and read-only.")
            client_ip = client_ip_for_rate_limit(request)
            fetch_limiter.check_and_record(client_ip)
            draft = await asyncio.to_thread(
                fetch_url_draft,
                req.url,
                resolver=url_resolver or default_dns_resolver,
                transport=url_transport,
            )
            draft["workspace_id"] = workspace_id
            return draft
        except HTTPException:
            raise
        except RateLimitExceededError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except (SSRFBlockedError, RobotsDisallowedError, URLFetchError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.post("/workspaces/{workspace_id}/ingest/preview")
    async def ws_ingest_preview(workspace_id: str, request: Request) -> dict[str, Any]:
        mgr = _mgr()
        try:
            require_ingest_enabled()
            articles, _cap = await _parse_ingest_request(request)
            async with mgr.lease(workspace_id) as ws:
                if ws.meta.status == "archived":
                    raise WorkspaceArchivedError(
                        f"Workspace {workspace_id} is archived and read-only."
                    )
                res = preview_ingest(ws.store, articles)
                res["workspace_id"] = ws.workspace_id
                return res
        except HTTPException:
            raise
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.post("/workspaces/{workspace_id}/ingest", status_code=202)
    async def ws_ingest(workspace_id: str, request: Request) -> dict[str, Any]:
        mgr = _mgr()
        try:
            require_ingest_enabled()
            articles, max_calls = await _parse_ingest_request(request)
            async with mgr.lease(workspace_id) as ws:
                job_id = enqueue_ingest_job(mgr, ws, articles, max_llm_calls=max_calls)
            worker = getattr(app.state, "job_worker", None)
            if worker is not None:
                worker.wake()
            return {"job_id": job_id, "status": "queued", "workspace_id": workspace_id}
        except HTTPException:
            raise
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.get("/workspaces/{workspace_id}/jobs")
    async def ws_list_jobs(workspace_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                return {"workspace_id": ws.workspace_id, "jobs": list_jobs(ws.store)}
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.get("/workspaces/{workspace_id}/jobs/{job_id}")
    async def ws_get_job(workspace_id: str, job_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                info = get_job(ws.store, job_id)
                info["workspace_id"] = ws.workspace_id
                return info
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.post("/workspaces/{workspace_id}/jobs/{job_id}/cancel")
    async def ws_cancel_job(workspace_id: str, job_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            require_ingest_enabled()
            async with mgr.lease(workspace_id) as ws:
                info = cancel_job(mgr, ws, job_id)
                info["workspace_id"] = ws.workspace_id
                return info
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.post("/workspaces/{workspace_id}/jobs/{job_id}/retry")
    async def ws_retry_job(workspace_id: str, job_id: str, max_llm_calls: int | None = None) -> dict[str, Any]:
        mgr = _mgr()
        try:
            require_ingest_enabled()
            async with mgr.lease(workspace_id) as ws:
                info = retry_job(mgr, ws, job_id, max_llm_calls=max_llm_calls)
                info["workspace_id"] = ws.workspace_id
            worker = getattr(app.state, "job_worker", None)
            if worker is not None:
                worker.wake()
            return info
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.get("/workspaces/{workspace_id}/documents")
    async def ws_list_documents(workspace_id: str) -> dict[str, Any]:
        mgr = _mgr()
        try:
            async with mgr.lease(workspace_id) as ws:
                return {
                    "workspace_id": ws.workspace_id,
                    "fictional": ws.fictional,
                    "documents": list_workspace_documents(ws.store),
                }
        except Exception as exc:
            raise _map_job_error(exc) from exc

    @app.get("/workspaces/{workspace_id}/documents/{version_id}")
    async def ws_document_detail(workspace_id: str, version_id: str) -> dict[str, Any]:
        return await _do_document(workspace_id, version_id)

    @app.get("/workspaces/{workspace_id}/documents/{version_id}/claims")
    async def ws_document_claims(workspace_id: str, version_id: str) -> dict[str, Any]:
        return await _do_document_claims(workspace_id, version_id)

    # --- Legacy Unprefixed Aliases (default workspace) ---

    @app.post("/ask")
    async def ask(req: AskRequest, request: Request) -> dict[str, Any]:
        return await _do_ask(_mgr().default_workspace_id(), req, request)

    @app.get("/snapshots")
    async def snapshots() -> dict[str, Any]:
        return await _do_snapshots(_mgr().default_workspace_id())

    @app.get("/snapshots/{known_at}/claims")
    async def snapshot_claims(known_at: str, as_of: str | None = None) -> dict[str, Any]:
        return await _do_snapshot_claims(_mgr().default_workspace_id(), known_at, as_of=as_of)

    @app.get("/diff")
    async def diff(since: str, until: str) -> dict[str, Any]:
        return await _do_diff(_mgr().default_workspace_id(), since, until)

    @app.get("/discrepancies")
    async def discrepancies() -> dict[str, Any]:
        return await _do_discrepancies(_mgr().default_workspace_id())

    @app.post("/discrepancies/{discrepancy_id}/reviews")
    async def review_discrepancy(discrepancy_id: str, req: ReviewRequest) -> dict[str, Any]:
        return await _do_review(_mgr().default_workspace_id(), discrepancy_id, req)

    @app.get("/documents")
    async def list_documents_legacy() -> dict[str, Any]:
        mgr = _mgr()
        ws_id = mgr.default_workspace_id()
        async with mgr.lease(ws_id) as ws:
            return {
                "workspace_id": ws.workspace_id,
                "fictional": ws.fictional,
                "documents": list_workspace_documents(ws.store),
            }

    @app.get("/documents/{version_id}")
    async def document_detail(version_id: str) -> dict[str, Any]:
        return await _do_document(_mgr().default_workspace_id(), version_id)

    return app


app = create_app()
