"""CaseGraph FastAPI application serving the FICTIONAL incident workspace and static UI (Step C)."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from casegraph.config import load_env
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.ingestion.extract import (
    LitellmJSONClient,
    ingest_incident_manifest,
)
from casegraph.ingestion.fictional_seed import fictional_seed_extractions
from casegraph.reasoning.answer import Answerer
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

STATIC_DIR = Path(__file__).resolve().parents[3] / "app" / "static"
DEFAULT_MANIFEST = Path(os.environ.get("CASEGRAPH_MANIFEST", "data/incident/manifest.json"))
DEFAULT_SEED_FILE = Path(os.environ.get("CASEGRAPH_SEED_EXTRACTIONS", "data/incident/seed_extractions.json"))
DEFAULT_WORKSPACE = Path(os.environ.get("CASEGRAPH_WORKSPACE_DIR", "data/workspace_fictional"))


class AskRequest(BaseModel):
    question: str
    known_at: str | None = None
    as_of: str | None = None


class ReviewRequest(BaseModel):
    status: str
    note: str | None = None


class WorkspaceState:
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

    env_file_vals = dotenv_values(".env") if Path(".env").exists() else {}
    has_openai = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    has_openrouter = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    has_gemini = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    has_groq = bool(os.environ.get("GROQ_API_KEY", "").strip())
    has_key = has_openai or has_openrouter or has_gemini or has_groq
    allow_demo_stub = os.environ.get("CASEGRAPH_DEMO_MODE", "").lower() == "stub"

    env_openai = bool((env_file_vals.get("OPENAI_API_KEY") or "").strip())
    env_gemini = bool((env_file_vals.get("GEMINI_API_KEY") or "").strip())
    env_openrouter = bool((env_file_vals.get("OPENROUTER_API_KEY") or "").strip())
    env_groq = bool((env_file_vals.get("GROQ_API_KEY") or "").strip())

    # Prefer keys configured in .env over a potentially stale shell key.
    if env_openai:
        default_model = "gpt-4o-mini"
    elif env_gemini:
        default_model = "gemini/gemini-3.5-flash-lite"
    elif env_openrouter:
        default_model = "openrouter/openai/gpt-4o-mini"
    elif env_groq:
        default_model = "groq/openai/gpt-oss-120b"
    elif has_openai:
        default_model = "gpt-4o-mini"
    elif has_gemini:
        default_model = "gemini/gemini-3.5-flash-lite"
    elif has_openrouter:
        default_model = "openrouter/openai/gpt-4o-mini"
    else:
        default_model = "groq/openai/gpt-oss-120b" if has_groq else "gpt-4o-mini"
    chosen_model = os.environ.get("CASEGRAPH_MODEL", default_model)

    llm_client = llm_override
    if llm_client is None and has_key and not allow_demo_stub:
        llm_client = LitellmJSONClient(model=chosen_model)
    elif llm_client is None and (allow_demo_stub or seed_data is not None):
        llm_client = _DemoSeedFallbackLLM()

    if manifest_path.exists():
        if seed_data is None and llm_override is None and (not has_key or allow_demo_stub):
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
    elif has_key and not allow_demo_stub:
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


def create_app(state: WorkspaceState | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if state is not None:
            app.state.cg = state
            yield
            return
        ws = await bootstrap_workspace()
        app.state.cg = ws
        try:
            yield
        finally:
            await ws.gateway.__aexit__(None, None, None)
            ws.store.close()

    app = FastAPI(title="CaseGraph (FICTIONAL Demo)", version="0.1.0", lifespan=lifespan)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> Any:
        page = STATIC_DIR / "index.html"
        if page.exists():
            return FileResponse(page)
        return HTMLResponse("<h1>CaseGraph API</h1><p>Static UI missing.</p>")

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
        snaps = list_snapshots(ws.store)
        discs = list_discrepancies(ws.store)
        return {
            "status": "ok",
            "fictional": ws.fictional,
            "notice": ws.notice,
            "backend": ws.gateway.backend,
            "answer_mode": ws.answerer.mode,
            "answer_model": ws.answerer.model,
            "snapshots": len(snaps),
            "discrepancies": len(discs),
        }

    @app.post("/ask")
    async def ask(req: AskRequest) -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
        if not req.question.strip():
            raise HTTPException(status_code=400, detail="question must not be empty")
        result = await ask_incident(
            store=ws.store,
            gateway=ws.gateway,
            answerer=ws.answerer,
            question=req.question.strip(),
            known_at=req.known_at,
            as_of=req.as_of,
        )
        result["fictional"] = ws.fictional
        result["notice"] = ws.notice
        return result

    @app.get("/snapshots")
    def snapshots() -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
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
        return {"fictional": ws.fictional, "notice": ws.notice, "snapshots": items}

    @app.get("/snapshots/{known_at}/claims")
    def snapshot_claims(known_at: str, as_of: str | None = None) -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
        claims = claims_at_snapshot(ws.store, known_at, as_of=as_of)
        return {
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
                    "attributed_to": c.attributed_to,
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

    @app.get("/diff")
    async def diff(since: str, until: str) -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
        d = await diff_snapshots(ws.store, since, until)
        return {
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
                    "quote": c.quote,
                }
                for c in d.added
            ],
            "revised": [
                {
                    "old": {"claim_key": o.claim_key, "value_raw": o.value_raw, "quote": o.quote},
                    "new": {"claim_key": n.claim_key, "value_raw": n.value_raw, "quote": n.quote},
                }
                for o, n in d.revised
            ],
            "retired": [
                {
                    "claim_key": c.claim_key,
                    "subject_id": c.subject_id,
                    "predicate": c.predicate,
                    "value_raw": c.value_raw,
                }
                for c in d.retired
            ],
            "cross_check_warnings": d.cross_check_warnings,
        }

    @app.get("/discrepancies")
    def discrepancies() -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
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
        return {"fictional": ws.fictional, "notice": ws.notice, "discrepancies": items}

    @app.post("/discrepancies/{discrepancy_id}/reviews")
    def review_discrepancy(discrepancy_id: str, req: ReviewRequest) -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
        try:
            return record_review(
                ws.store, discrepancy_id=discrepancy_id, status=req.status, note=req.note
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/documents/{version_id}")
    def document_detail(version_id: str) -> dict[str, Any]:
        ws: WorkspaceState = app.state.cg
        row = ws.store.execute(
            "SELECT dv.version_id, dv.document_id, dv.body, dv.published_at, d.publisher, d.title "
            "FROM document_versions dv JOIN documents d ON d.document_id = dv.document_id "
            "WHERE dv.version_id = ?",
            (version_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="document version not found")
        claims = ws.store.execute(
            "SELECT claim_key, predicate, value_raw, quote, char_start, char_end "
            "FROM claims WHERE version_id = ? AND state = 'active'",
            (version_id,),
        ).fetchall()
        return {
            "fictional": ws.fictional,
            "document": dict(row),
            "claims": [dict(c) for c in claims],
        }

    return app


app = create_app()
