"""Background ingestion jobs, validation, preview/cost estimation, and worker loop (Phase 2 Part A)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dateutil.parser import isoparse
from dotenv import dotenv_values

from casegraph.config import MissingCredentialsError, load_env
from casegraph.ingestion.extract import (
    EXTRACT_PROMPT_VERSION,
    BudgetExceededError,
    JobCancelledError,
    LitellmJSONClient,
    ingest_batch,
    resolve_canonical_url,
)
from casegraph.ingestion.normalize import normalize_body
from casegraph.ingestion.pdf_extract import (
    PDFTooLargeError,
    PDFValidationError,
    extract_pdf_document,
)
from casegraph.reasoning.discrepancy import detect_and_store_discrepancies
from casegraph.storage.sqlite import (
    EvidenceStore,
    content_hash,
    document_id_from_url,
    version_id_for,
)
from casegraph.workspaces.costs import (
    UnknownModelPriceError,
    compute_cost_usd,
    worst_case_call_cost_usd,
)
from casegraph.workspaces.manager import (
    WorkspaceArchivedError,
    WorkspaceConflictError,
    WorkspaceHandle,
    WorkspaceManager,
    WorkspaceNotFoundError,
)

log = logging.getLogger(__name__)

MAX_ARTICLES_PER_REQUEST = 50
MAX_ARTICLE_BODY_BYTES = 200 * 1024
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_QUEUED_JOBS_PER_WORKSPACE = 5
ALLOWED_UPLOAD_EXTENSIONS = frozenset({".txt", ".md", ".json", ".html", ".htm", ".pdf"})
ISO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$")


class IngestDisabledError(PermissionError):
    """Raised when CASEGRAPH_INGEST_ENABLED is not enabled."""


class PayloadTooLargeError(ValueError):
    """Raised when article count, body size, or upload size exceeds configured caps."""


class PayloadValidationError(ValueError):
    """Raised when one or more articles fail schema or date validation."""

    def __init__(self, message: str, *, item_errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.item_errors = item_errors or []


class TooManyQueuedJobsError(WorkspaceConflictError):
    """Raised when a workspace exceeds MAX_QUEUED_JOBS_PER_WORKSPACE."""


class SpendCapExceededError(RuntimeError):
    """Raised when a workspace has reached its spend_cap_usd."""


class JobNotFoundError(KeyError):
    """Raised when a job_id is not present in the workspace."""


class JobStateError(WorkspaceConflictError):
    """Raised when a job transition (e.g. retrying a committed job) is invalid."""


def ingest_enabled() -> bool:
    """Return True only when CASEGRAPH_INGEST_ENABLED is explicitly truthy."""
    return os.environ.get("CASEGRAPH_INGEST_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def require_ingest_enabled() -> None:
    if not ingest_enabled():
        raise IngestDisabledError(
            "Ingestion is disabled on this server (set CASEGRAPH_INGEST_ENABLED=true to enable)."
        )


def resolve_live_model() -> str:
    """Resolve configured LLM model name without triggering network calls."""
    load_env()
    env_file_vals = dotenv_values(".env") if Path(".env").exists() else {}
    has_openai = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    has_openrouter = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    prefer_openrouter = has_openrouter and (
        bool((env_file_vals.get("OPENROUTER_API_KEY") or "").strip())
        and not bool((env_file_vals.get("OPENAI_API_KEY") or "").strip())
        or not has_openai
    )
    default_model = "openrouter/openai/gpt-4o-mini" if prefer_openrouter else "gpt-4o-mini"
    return os.environ.get("CASEGRAPH_MODEL", default_model)


def build_live_llm_client() -> LitellmJSONClient:
    """Construct a real LLM client or raise MissingCredentialsError (never fallback to stub)."""
    load_env()
    model = resolve_live_model()
    has_openai = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    has_openrouter = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    if model.startswith("openrouter/"):
        if not has_openrouter:
            raise MissingCredentialsError(
                f"Live extraction with model {model!r} requires OPENROUTER_API_KEY; "
                "silent fallback to stub is disabled."
            )
    elif not has_openai and not has_openrouter:
        raise MissingCredentialsError(
            "Live extraction requires OPENAI_API_KEY or OPENROUTER_API_KEY; "
            "silent fallback to stub is disabled."
        )
    return LitellmJSONClient(model=model)


class _HTMLTextExtractor(HTMLParser):
    """Strip scripts/styles cleanly while extracting page title and plain text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript"}:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "article", "section"}:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in {"p", "div", "li", "h1", "h2", "h3", "h4", "article", "section"}:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.text_parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(unescape(f"&#{name};"))


def _strip_html(raw_html: str) -> tuple[str | None, str]:
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    title = "".join(parser.title_parts).strip() or None
    text = re.sub(r"[ \t]+", " ", "".join(parser.text_parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return title, text


def parse_uploaded_files(
    files: list[tuple[str, bytes]],
    *,
    metadata_by_name: dict[str, dict[str, Any]] | None = None,
    defaults: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Decode uploaded .txt/.md/.json/.html files into normalized article dicts without touching disk paths."""
    if not files:
        raise PayloadValidationError("No files uploaded.")

    total_bytes = sum(len(raw) for _name, raw in files)
    if total_bytes > MAX_UPLOAD_BYTES:
        raise PayloadTooLargeError(
            f"Total upload size ({total_bytes} bytes) exceeds 5 MB cap ({MAX_UPLOAD_BYTES} bytes)."
        )

    meta_map = metadata_by_name or {}
    default_meta = defaults or {}
    articles: list[dict[str, Any]] = []

    for idx, (raw_filename, content) in enumerate(files):
        if len(content) > MAX_UPLOAD_BYTES:
            raise PayloadTooLargeError(
                f"Uploaded file #{idx + 1} exceeds 5 MB cap ({MAX_UPLOAD_BYTES} bytes)."
            )
        safe_display = Path(raw_filename or f"upload_{idx}.txt").name
        ext = Path(safe_display).suffix.lower()
        if ext not in ALLOWED_UPLOAD_EXTENSIONS:
            raise PayloadValidationError(
                f"Unsupported file extension {ext!r} for upload {safe_display!r}; "
                "allowed: .txt, .md, .json, .html, .pdf."
            )

        file_meta = {**default_meta, **meta_map.get(safe_display, {})}
        if ext == ".pdf":
            try:
                pdf_doc = extract_pdf_document(content)
            except PDFTooLargeError as exc:
                raise PayloadTooLargeError(str(exc)) from exc
            except PDFValidationError as exc:
                raise PayloadValidationError(str(exc)) from exc
            stem_title = Path(safe_display).stem.replace("_", " ").replace("-", " ").strip()
            articles.append(
                {
                    "title": file_meta.get("title") or pdf_doc["title"] or stem_title,
                    "publisher": file_meta.get("publisher", ""),
                    "published_at": file_meta.get("published_at", ""),
                    "canonical_url": file_meta.get("canonical_url"),
                    "author": file_meta.get("author") or pdf_doc["author"] or None,
                    "body": pdf_doc["body"],
                    "page_spans": pdf_doc["page_spans"],
                    "source_format": "pdf",
                }
            )
            if len(articles) > MAX_ARTICLES_PER_REQUEST:
                raise PayloadTooLargeError(
                    f"Article count exceeds per-request cap of {MAX_ARTICLES_PER_REQUEST}."
                )
            continue

        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PayloadValidationError(
                f"Uploaded file {safe_display!r} is not valid UTF-8 text."
            ) from exc

        if ext == ".json":
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise PayloadValidationError(
                    f"Uploaded JSON file {safe_display!r} is invalid JSON: {exc}"
                ) from exc
            if isinstance(parsed, dict) and isinstance(parsed.get("articles"), list):
                for entry in parsed["articles"]:
                    if not isinstance(entry, dict):
                        raise PayloadValidationError(
                            f"JSON articles array in {safe_display!r} must contain objects."
                        )
                    articles.append({**default_meta, **entry})
            elif isinstance(parsed, dict):
                articles.append({**file_meta, **parsed})
            elif isinstance(parsed, list):
                for entry in parsed:
                    if not isinstance(entry, dict):
                        raise PayloadValidationError(
                            f"JSON list in {safe_display!r} must contain article objects."
                        )
                    articles.append({**default_meta, **entry})
            else:
                raise PayloadValidationError(
                    f"Uploaded JSON file {safe_display!r} must be an object or {{articles:[...]}}."
                )
        elif ext in {".html", ".htm"}:
            html_title, body_text = _strip_html(text)
            stem_title = Path(safe_display).stem.replace("_", " ").replace("-", " ").strip()
            articles.append(
                {
                    "title": file_meta.get("title") or html_title or stem_title,
                    "publisher": file_meta.get("publisher", ""),
                    "published_at": file_meta.get("published_at", ""),
                    "canonical_url": file_meta.get("canonical_url"),
                    "author": file_meta.get("author"),
                    "body": body_text,
                }
            )
        else:
            stem_title = Path(safe_display).stem.replace("_", " ").replace("-", " ").strip()
            articles.append(
                {
                    "title": file_meta.get("title") or stem_title,
                    "publisher": file_meta.get("publisher", ""),
                    "published_at": file_meta.get("published_at", ""),
                    "canonical_url": file_meta.get("canonical_url"),
                    "author": file_meta.get("author"),
                    "body": text,
                }
            )

        if len(articles) > MAX_ARTICLES_PER_REQUEST:
            raise PayloadTooLargeError(
                f"Article count exceeds per-request cap of {MAX_ARTICLES_PER_REQUEST}."
            )

    return articles


def _validate_published_at(raw_value: Any) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError("published_at is required (ISO-8601 date, e.g. 2026-04-02 or 2026-04-02T14:30:00Z).")
    cleaned = raw_value.strip()
    if not ISO_DATE_PREFIX_RE.match(cleaned):
        raise ValueError(f"Invalid published_at {cleaned!r}; expected ISO-8601 date starting with YYYY-MM-DD.")
    try:
        isoparse(cleaned)
    except ValueError as exc:
        raise ValueError(f"Unparseable published_at {cleaned!r}: {exc}") from exc
    return cleaned


def _validate_canonical_url(raw_value: Any) -> str | None:
    if raw_value is None:
        return None
    val = str(raw_value).strip()
    if not val:
        return None
    if any(ord(ch) < 32 for ch in val):
        raise ValueError("canonical_url contains control characters.")
    if "://" in val or val.startswith(("javascript:", "data:")):
        parsed = urlparse(val)
        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError(f"canonical_url must use http or https scheme, got {parsed.scheme!r}.")
        if not parsed.netloc:
            raise ValueError("canonical_url is missing host.")
    return val


def inspect_articles(
    store: EvidenceStore | None,
    articles: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate normalized article payloads and detect duplicates without writing anything.

    Returns ``(validated_items_meta, normalized_articles_for_ok_or_dup)``.
    Raises PayloadTooLargeError if count or any body exceeds size limits.
    """
    if not isinstance(articles, list) or len(articles) == 0:
        raise PayloadValidationError("articles must be a non-empty list.")
    if len(articles) > MAX_ARTICLES_PER_REQUEST:
        raise PayloadTooLargeError(
            f"Received {len(articles)} articles; max per request is {MAX_ARTICLES_PER_REQUEST}."
        )

    results: list[dict[str, Any]] = []
    normalized_articles: list[dict[str, Any]] = []
    seen_versions_in_batch: set[str] = set()

    for idx, raw_art in enumerate(articles):
        if not isinstance(raw_art, dict):
            results.append(
                {
                    "index": idx,
                    "item_ref": f"item-{idx}",
                    "title": "",
                    "status": "error",
                    "error": "Article entry must be a JSON object.",
                    "version_id": None,
                }
            )
            continue

        title = str(raw_art.get("title") or "").strip()
        publisher = str(raw_art.get("publisher") or "").strip()
        author = str(raw_art.get("author") or "").strip() or None
        raw_body = raw_art.get("body")
        body_str = raw_body if isinstance(raw_body, str) else ""
        body_bytes = len(body_str.encode("utf-8"))
        max_body = (
            MAX_UPLOAD_BYTES
            if raw_art.get("source_format") == "pdf"
            else MAX_ARTICLE_BODY_BYTES
        )
        if body_bytes > max_body:
            raise PayloadTooLargeError(
                f"Article #{idx + 1} ({title or 'untitled'}) body ({body_bytes} bytes) exceeds cap ({max_body} bytes)."
            )

        errors: list[str] = []
        if not title:
            errors.append("title is required.")
        if not publisher:
            errors.append("publisher is required.")
        norm_body = normalize_body(body_str)
        if not norm_body:
            errors.append("body is required and must be non-empty.")

        pub_at: str | None = None
        try:
            pub_at = _validate_published_at(raw_art.get("published_at"))
        except ValueError as exc:
            errors.append(str(exc))

        canon_url: str | None = None
        try:
            canon_url = _validate_canonical_url(raw_art.get("canonical_url"))
        except ValueError as exc:
            errors.append(str(exc))

        if errors:
            results.append(
                {
                    "index": idx,
                    "item_ref": f"item-{idx}",
                    "title": title,
                    "status": "error",
                    "error": " ".join(errors),
                    "version_id": None,
                }
            )
            continue

        clean_art: dict[str, Any] = {
            "title": title,
            "publisher": publisher,
            "published_at": pub_at,
            "canonical_url": canon_url,
            "author": author,
            "retrieved_at": str(raw_art.get("retrieved_at") or "").strip() or None,
            "body": norm_body,
        }
        if isinstance(raw_art.get("page_spans"), list):
            clean_art["page_spans"] = raw_art["page_spans"]
        if raw_art.get("source_format"):
            clean_art["source_format"] = raw_art["source_format"]
        url = resolve_canonical_url(clean_art)
        doc_id = document_id_from_url(url)
        ver_id = version_id_for(doc_id, content_hash(norm_body))
        item_ref = f"item-{idx}-{ver_id[:12]}"
        clean_art["item_ref"] = item_ref

        is_dup = False
        if ver_id in seen_versions_in_batch:
            is_dup = True
        elif store is not None:
            row = store.execute(
                "SELECT 1 FROM ingestion_runs WHERE version_id = ? AND status = 'committed' LIMIT 1",
                (ver_id,),
            ).fetchone()
            is_dup = row is not None
        seen_versions_in_batch.add(ver_id)

        results.append(
            {
                "index": idx,
                "item_ref": item_ref,
                "title": title,
                "publisher": publisher,
                "published_at": pub_at,
                "status": "duplicate" if is_dup else "ok",
                "error": None,
                "version_id": ver_id,
                "body_bytes": len(norm_body.encode("utf-8")),
            }
        )
        normalized_articles.append(clean_art)

    return results, normalized_articles


def preview_ingest(
    store: EvidenceStore,
    articles: list[dict[str, Any]],
    *,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Validate and estimate tokens/calls/cost for a batch without mutating SQLite or Kuzu."""
    chosen_model = model_name or resolve_live_model()
    items, clean_articles = inspect_articles(store, articles)

    new_items = [it for it in items if it["status"] == "ok"]
    dup_items = [it for it in items if it["status"] == "duplicate"]
    err_items = [it for it in items if it["status"] == "error"]

    # Approximate prompt + body + structured JSON output tokens per new article.
    new_idx_bodies = {
        clean["item_ref"]: len(clean["body"]) for clean in clean_articles
    }
    extract_in = sum(max(250, new_idx_bodies.get(it["item_ref"], 0) // 4 + 350) for it in new_items)
    extract_out = len(new_items) * 320

    # Conservative upper estimate on discrepancy adjudication calls for newly added articles.
    est_adjudicate = min(len(new_items) * 2, len(new_items) * (len(new_items) + 1))
    adj_in = est_adjudicate * 220
    adj_out = est_adjudicate * 80

    total_in = extract_in + adj_in
    total_out = extract_out + adj_out
    approx_tokens = total_in + total_out

    return {
        "article_count": len(items),
        "new_articles": len(new_items),
        "duplicate_articles": len(dup_items),
        "error_articles": len(err_items),
        "approx_tokens": approx_tokens,
        "estimated_extract_calls": len(new_items),
        "estimated_adjudicate_calls": est_adjudicate,
        "estimated_llm_calls": len(new_items) + est_adjudicate,
        "estimated_cost_usd": compute_cost_usd(chosen_model, total_in, total_out),
        "model": chosen_model,
        "can_submit": len(err_items) == 0 and len(items) > 0,
        "items": items,
    }


def _compute_max_llm_calls(article_count: int, override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    env_override = os.environ.get("CASEGRAPH_JOB_MAX_LLM_CALLS", "").strip()
    if env_override:
        return max(1, int(env_override))
    return max(2, article_count * 4)


def enqueue_ingest_job(
    manager: WorkspaceManager,
    handle: WorkspaceHandle,
    articles: list[dict[str, Any]],
    *,
    max_llm_calls: int | None = None,
) -> str:
    """Validate an article batch and enqueue an asynchronous ingestion job."""
    meta = handle.meta
    if meta.status == "archived":
        raise WorkspaceArchivedError(f"Workspace {meta.workspace_id} is archived and read-only.")
    if meta.status != "active":
        raise WorkspaceNotFoundError(f"Workspace {meta.workspace_id} is not available.")

    if meta.spend_cap_usd is not None and meta.spent_usd >= meta.spend_cap_usd:
        raise SpendCapExceededError(
            f"Workspace spend cap (${meta.spend_cap_usd:.4f}) already reached (${meta.spent_usd:.4f} spent)."
        )

    active_row = handle.store.execute(
        "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
    ).fetchone()
    if int(active_row[0]) >= MAX_QUEUED_JOBS_PER_WORKSPACE:
        raise TooManyQueuedJobsError(
            f"Workspace already has {MAX_QUEUED_JOBS_PER_WORKSPACE} queued/running jobs."
        )

    items_meta, clean_articles = inspect_articles(handle.store, articles)
    bad = [it for it in items_meta if it["status"] == "error"]
    if bad:
        raise PayloadValidationError(
            f"{len(bad)} article(s) failed validation.",
            item_errors=bad,
        )

    job_id = uuid.uuid4().hex
    now = datetime.now(UTC).isoformat(timespec="seconds")
    call_cap = _compute_max_llm_calls(len(clean_articles), override=max_llm_calls)
    payload_obj = {"articles": clean_articles}

    # Save validated raw JSON under generated job_id inside uploads/ for auditability.
    uploads_dir = meta.storage_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    (uploads_dir / f"{job_id}.json").write_text(json.dumps(payload_obj, indent=2), encoding="utf-8")

    handle.store.execute(
        "INSERT INTO jobs"
        "(job_id, kind, status, payload_json, done, total, error, attempts, cancel_requested, "
        "max_llm_calls, llm_calls_used, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            job_id,
            "ingest",
            "queued",
            json.dumps(payload_obj),
            0,
            len(clean_articles),
            None,
            0,
            0,
            call_cap,
            0,
            now,
        ),
    )
    for art, meta_row in zip(clean_articles, items_meta, strict=True):
        handle.store.execute(
            "INSERT INTO job_items(job_id, item_ref, status, error, version_id, llm_calls) "
            "VALUES (?,?,?,?,?,?)",
            (job_id, art["item_ref"], "queued", None, meta_row["version_id"], 0),
        )
    handle.store.commit()
    manager.enqueue_pending_job(meta.workspace_id, job_id, now)
    return job_id


def _job_usage_summary(store: EvidenceStore, job_id: str) -> tuple[float | None, bool]:
    row = store.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) AS known_cost, "
        "MAX(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS has_unknown, "
        "COUNT(*) AS n_calls "
        "FROM llm_usage WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if row is None or int(row["n_calls"] or 0) == 0:
        return 0.0, False
    has_unknown = bool(row["has_unknown"])
    known_cost = round(float(row["known_cost"] or 0.0), 8)
    return (None if has_unknown and known_cost == 0.0 else known_cost), has_unknown


def _row_to_job_dict(
    row: Any,
    *,
    include_items: bool = False,
    items: list[Any] | None = None,
    cost_usd: float | None = 0.0,
    cost_unknown: bool = False,
) -> dict[str, Any]:
    title_by_ref: dict[str, str] = {}
    publisher_by_ref: dict[str, str] = {}
    published_by_ref: dict[str, str | None] = {}
    if row["payload_json"]:
        try:
            payload = json.loads(row["payload_json"])
            for art in payload.get("articles", []):
                ref = str(art.get("item_ref") or "")
                title_by_ref[ref] = str(art.get("title") or "")
                publisher_by_ref[ref] = str(art.get("publisher") or "")
                published_by_ref[ref] = art.get("published_at")
        except json.JSONDecodeError:
            log.debug("Ignoring malformed job payload_json while formatting job %s", row["job_id"])

    out: dict[str, Any] = {
        "job_id": row["job_id"],
        "kind": row["kind"],
        "status": row["status"],
        "done": int(row["done"] or 0),
        "total": int(row["total"] or 0),
        "error": row["error"],
        "attempts": int(row["attempts"] or 0),
        "cancel_requested": bool(row["cancel_requested"]),
        "max_llm_calls": row["max_llm_calls"],
        "llm_calls_used": int(row["llm_calls_used"] or 0),
        "cost_usd": cost_usd,
        "cost_unknown": cost_unknown,
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
    if include_items and items is not None:
        out["items"] = [
            {
                "item_ref": it["item_ref"],
                "title": title_by_ref.get(it["item_ref"], it["item_ref"]),
                "publisher": publisher_by_ref.get(it["item_ref"], ""),
                "published_at": published_by_ref.get(it["item_ref"]),
                "status": it["status"],
                "error": it["error"],
                "version_id": it["version_id"],
                "llm_calls": int(it["llm_calls"] or 0),
            }
            for it in items
        ]
    return out


def list_jobs(store: EvidenceStore) -> list[dict[str, Any]]:
    rows = store.execute(
        "SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        cost_usd, cost_unknown = _job_usage_summary(store, r["job_id"])
        out.append(_row_to_job_dict(r, cost_usd=cost_usd, cost_unknown=cost_unknown))
    return out


def get_job(store: EvidenceStore, job_id: str) -> dict[str, Any]:
    row = store.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise JobNotFoundError(f"Job {job_id!r} not found.")
    items = store.execute(
        "SELECT * FROM job_items WHERE job_id = ? ORDER BY rowid ASC",
        (job_id,),
    ).fetchall()
    cost_usd, cost_unknown = _job_usage_summary(store, job_id)
    return _row_to_job_dict(
        row, include_items=True, items=items, cost_usd=cost_usd, cost_unknown=cost_unknown
    )


def cancel_job(manager: WorkspaceManager, handle: WorkspaceHandle, job_id: str) -> dict[str, Any]:
    row = handle.store.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise JobNotFoundError(f"Job {job_id!r} not found.")

    status = str(row["status"])
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if status == "queued":
        handle.store.execute(
            "UPDATE jobs SET status = 'cancelled', cancel_requested = 1, error = 'cancelled', finished_at = ? "
            "WHERE job_id = ?",
            (now, job_id),
        )
        handle.store.execute(
            "UPDATE job_items SET status = 'cancelled' WHERE job_id = ? AND status = 'queued'",
            (job_id,),
        )
        handle.store.commit()
        manager.remove_pending_job(handle.meta.workspace_id, job_id)
    elif status == "running":
        handle.store.execute(
            "UPDATE jobs SET cancel_requested = 1 WHERE job_id = ?",
            (job_id,),
        )
        handle.store.commit()
    return get_job(handle.store, job_id)


def retry_job(
    manager: WorkspaceManager,
    handle: WorkspaceHandle,
    job_id: str,
    *,
    max_llm_calls: int | None = None,
) -> dict[str, Any]:
    if handle.meta.status == "archived":
        raise WorkspaceArchivedError(f"Workspace {handle.meta.workspace_id} is archived and read-only.")
    if handle.meta.spend_cap_usd is not None and handle.meta.spent_usd >= handle.meta.spend_cap_usd:
        raise SpendCapExceededError(
            f"Workspace spend cap (${handle.meta.spend_cap_usd:.4f}) already reached."
        )

    row = handle.store.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise JobNotFoundError(f"Job {job_id!r} not found.")
    if row["status"] not in {"failed", "cancelled"}:
        raise JobStateError(f"Only failed or cancelled jobs can be retried (current status: {row['status']}).")

    active_row = handle.store.execute(
        "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
    ).fetchone()
    if int(active_row[0]) >= MAX_QUEUED_JOBS_PER_WORKSPACE:
        raise TooManyQueuedJobsError(
            f"Workspace already has {MAX_QUEUED_JOBS_PER_WORKSPACE} queued/running jobs."
        )

    handle.store.execute(
        "UPDATE job_items SET status = 'queued', error = NULL, llm_calls = 0 "
        "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
        (job_id,),
    )
    done_count = int(
        handle.store.execute(
            "SELECT COUNT(*) FROM job_items WHERE job_id = ? AND status IN ('committed', 'skipped')",
            (job_id,),
        ).fetchone()[0]
    )
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if max_llm_calls is not None:
        handle.store.execute(
            "UPDATE jobs SET status = 'queued', error = NULL, cancel_requested = 0, "
            "finished_at = NULL, done = ?, max_llm_calls = ? WHERE job_id = ?",
            (done_count, max(1, int(max_llm_calls)), job_id),
        )
    else:
        handle.store.execute(
            "UPDATE jobs SET status = 'queued', error = NULL, cancel_requested = 0, "
            "finished_at = NULL, done = ? WHERE job_id = ?",
            (done_count, job_id),
        )
    handle.store.commit()
    manager.enqueue_pending_job(handle.meta.workspace_id, job_id, str(row["created_at"] or now))
    return get_job(handle.store, job_id)


def list_workspace_documents(store: EvidenceStore) -> list[dict[str, Any]]:
    """Return ingested document versions with batch known_at, dedup role, cluster, and claim counts."""
    rows = store.execute(
        """
        SELECT
          d.document_id,
          d.canonical_url,
          d.publisher,
          d.title,
          d.author,
          dv.version_id,
          dv.published_at,
          dv.retrieved_at,
          dv.supersedes_version,
          dc.role AS dedup_role,
          dc.cluster_id,
          (
            SELECT ir.known_at
            FROM ingestion_runs ir
            WHERE ir.version_id = dv.version_id AND ir.status = 'committed'
            ORDER BY ir.finished_at DESC, ir.rowid DESC
            LIMIT 1
          ) AS known_at,
          (
            SELECT ir.status
            FROM ingestion_runs ir
            WHERE ir.version_id = dv.version_id
            ORDER BY CASE WHEN ir.status = 'committed' THEN 0 ELSE 1 END, ir.rowid DESC
            LIMIT 1
          ) AS run_status,
          (
            SELECT COUNT(*)
            FROM claims c
            WHERE c.version_id = dv.version_id AND c.state = 'active'
          ) AS claim_count,
          (
            SELECT COALESCE(SUM(u.cost_usd), 0.0)
            FROM llm_usage u
            WHERE u.version_id = dv.version_id AND u.cost_usd IS NOT NULL
          ) AS cost_usd,
          (
            SELECT EXISTS(
              SELECT 1 FROM llm_usage u
              WHERE u.version_id = dv.version_id AND u.cost_usd IS NULL
            )
          ) AS cost_unknown
        FROM document_versions dv
        JOIN documents d ON d.document_id = dv.document_id
        LEFT JOIN dedup_clusters dc ON dc.version_id = dv.version_id
        ORDER BY COALESCE(known_at, dv.retrieved_at, dv.published_at, '') DESC, d.title ASC
        """
    ).fetchall()
    return [
        {
            "document_id": r["document_id"],
            "version_id": r["version_id"],
            "title": r["title"],
            "publisher": r["publisher"],
            "author": r["author"],
            "canonical_url": r["canonical_url"],
            "published_at": r["published_at"],
            "known_at": r["known_at"],
            "dedup_role": r["dedup_role"] or "unclustered",
            "cluster_id": r["cluster_id"],
            "claim_count": int(r["claim_count"] or 0),
            "cost_usd": round(float(r["cost_usd"] or 0.0), 8),
            "cost_unknown": bool(r["cost_unknown"]),
            "status": r["run_status"] or "pending",
            "supersedes_version": r["supersedes_version"],
        }
        for r in rows
    ]


def _next_monotonic_known_at(store: EvidenceStore) -> str:
    """Return a batch known_at timestamp strictly greater than any committed batch in store."""
    now_dt = datetime.now(UTC)
    row = store.execute(
        "SELECT MAX(known_at) FROM ingestion_runs WHERE status = 'committed' AND known_at IS NOT NULL"
    ).fetchone()
    max_existing = str(row[0]) if row and row[0] else ""
    candidate = now_dt.isoformat(timespec="seconds")
    if max_existing and candidate <= max_existing:
        try:
            prev_dt = isoparse(max_existing)
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=UTC)
            candidate = max(now_dt, prev_dt + timedelta(seconds=1)).isoformat(timespec="seconds")
        except Exception:  # noqa: BLE001
            candidate = (now_dt + timedelta(seconds=1)).isoformat(timespec="seconds")
    return candidate


async def recover_interrupted_jobs(manager: WorkspaceManager) -> int:
    """On startup, mark jobs left in `running` as `failed` (`interrupted`) without scanning idle workspaces."""
    recovered = 0
    now = datetime.now(UTC).isoformat(timespec="seconds")
    for ws_id, job_id in manager.list_pending_jobs():
        try:
            meta = manager.get_metadata(ws_id)
        except WorkspaceNotFoundError:
            manager.remove_pending_job(ws_id, job_id)
            continue
        if meta.status != "active":
            manager.remove_pending_job(ws_id, job_id)
            continue
        async with manager.lease(ws_id) as handle:
            row = handle.store.execute(
                "SELECT status FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                manager.remove_pending_job(ws_id, job_id)
                continue
            status = str(row["status"])
            if status == "running":
                handle.store.execute(
                    "UPDATE jobs SET status = 'failed', error = 'interrupted', finished_at = ? "
                    "WHERE job_id = ?",
                    (now, job_id),
                )
                handle.store.execute(
                    "UPDATE job_items SET status = 'failed', error = 'interrupted' "
                    "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
                    (job_id,),
                )
                handle.store.commit()
                manager.remove_pending_job(ws_id, job_id)
                recovered += 1
            elif status in {"committed", "failed", "cancelled"}:
                manager.remove_pending_job(ws_id, job_id)
    return recovered


class JobWorker:
    """Single daemon thread polling `pending_jobs` and executing jobs on FastAPI's asyncio loop."""

    def __init__(
        self,
        manager: WorkspaceManager,
        *,
        llm_factory: Callable[[], Any] | None = None,
        poll_interval_s: float = 0.15,
        extract_concurrency: int | None = None,
    ) -> None:
        self.manager = manager
        self.llm_factory = llm_factory
        self.poll_interval_s = poll_interval_s
        self.extract_concurrency = extract_concurrency
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._loop = loop
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="casegraph-job-worker", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _resolve_llm(self) -> Any:
        if self.llm_factory is not None:
            return self.llm_factory()
        return build_live_llm_client()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            next_pair = None
            try:
                next_pair = self.manager.peek_next_pending_job()
            except Exception:
                log.exception("Failed to peek pending_jobs")

            if next_pair is not None and self._loop is not None and not self._loop.is_closed():
                ws_id, job_id = next_pair
                fut = asyncio.run_coroutine_threadsafe(self._run_job(ws_id, job_id), self._loop)
                try:
                    fut.result()
                except Exception:
                    log.exception("Unhandled error running job %s in workspace %s", job_id, ws_id)
                continue

            self._wake_event.wait(timeout=self.poll_interval_s)
            self._wake_event.clear()

    async def _run_job(self, ws_id: str, job_id: str) -> None:
        try:
            meta = self.manager.get_metadata(ws_id)
        except WorkspaceNotFoundError:
            self.manager.remove_pending_job(ws_id, job_id)
            return
        if meta.status != "active":
            self.manager.remove_pending_job(ws_id, job_id)
            return

        async with self.manager.lease(ws_id) as handle:
            store = handle.store
            job_row = store.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job_row is None:
                self.manager.remove_pending_job(ws_id, job_id)
                return

            now = datetime.now(UTC).isoformat(timespec="seconds")
            if job_row["status"] != "queued":
                if job_row["status"] in {"committed", "failed", "cancelled"}:
                    self.manager.remove_pending_job(ws_id, job_id)
                return

            if job_row["cancel_requested"]:
                store.execute(
                    "UPDATE jobs SET status = 'cancelled', error = 'cancelled', finished_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
                store.execute(
                    "UPDATE job_items SET status = 'cancelled' "
                    "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
                    (job_id,),
                )
                store.commit()
                self.manager.remove_pending_job(ws_id, job_id)
                return

            if handle.meta.spend_cap_usd is not None and handle.meta.spent_usd >= handle.meta.spend_cap_usd:
                store.execute(
                    "UPDATE jobs SET status = 'failed', error = 'budget_exceeded', finished_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
                store.commit()
                self.manager.remove_pending_job(ws_id, job_id)
                return

            try:
                llm = self._resolve_llm()
            except Exception as exc:  # noqa: BLE001
                store.execute(
                    "UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE job_id = ?",
                    (f"{type(exc).__name__}: {exc}", now, job_id),
                )
                store.commit()
                self.manager.remove_pending_job(ws_id, job_id)
                return

            payload = json.loads(job_row["payload_json"] or "{}")
            all_articles: list[dict[str, Any]] = payload.get("articles", [])
            item_rows = store.execute(
                "SELECT item_ref, status FROM job_items WHERE job_id = ?",
                (job_id,),
            ).fetchall()
            pending_refs = {
                str(r["item_ref"]) for r in item_rows if r["status"] not in {"committed", "skipped"}
            }
            articles_to_run = [a for a in all_articles if str(a.get("item_ref")) in pending_refs]

            store.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1, started_at = ? WHERE job_id = ?",
                (now, job_id),
            )
            store.execute(
                "UPDATE job_items SET status = 'running' WHERE job_id = ? AND status = 'queued'",
                (job_id,),
            )
            store.commit()

            max_calls = job_row["max_llm_calls"]
            prior_calls = int(job_row["llm_calls_used"] or 0)
            calls_in_items_at_start = int(
                store.execute(
                    "SELECT COALESCE(SUM(llm_calls), 0) FROM job_items WHERE job_id = ?",
                    (job_id,),
                ).fetchone()[0]
            )
            prior_non_item_calls = max(0, prior_calls - calls_in_items_at_start)
            remaining_calls = None if max_calls is None else max(0, int(max_calls) - prior_calls)
            known_at = _next_monotonic_known_at(store)

            def _cancel_check() -> bool:
                if self._stop_event.is_set():
                    return True
                r = store.execute("SELECT cancel_requested FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                return bool(r and r["cancel_requested"])

            def _on_item_done(
                item_ref: str,
                item_status: str,
                item_error: str | None,
                version_id: str | None,
                item_calls: int,
            ) -> None:
                store.execute(
                    "UPDATE job_items SET status = ?, error = ?, version_id = COALESCE(?, version_id), "
                    "llm_calls = llm_calls + ? WHERE job_id = ? AND item_ref = ?",
                    (item_status, item_error, version_id, int(item_calls), job_id, item_ref),
                )
                done_cnt = int(
                    store.execute(
                        "SELECT COUNT(*) FROM job_items WHERE job_id = ? AND status IN ('committed', 'skipped')",
                        (job_id,),
                    ).fetchone()[0]
                )
                used_sum = int(
                    store.execute(
                        "SELECT COALESCE(SUM(llm_calls), 0) FROM job_items WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()[0]
                )
                store.execute(
                    "UPDATE jobs SET done = ?, llm_calls_used = ? WHERE job_id = ?",
                    (done_cnt, prior_non_item_calls + used_sum, job_id),
                )
                store.commit()

            def _before_llm_call(
                _purpose: str, model_name: str, system_prompt: str, user_prompt: str
            ) -> float:
                max_out = int(getattr(llm, "max_tokens", 1024) or 1024)
                wc = worst_case_call_cost_usd(
                    model_name, system_prompt, user_prompt, max_out_tokens=max_out
                )
                return self.manager.reserve_budget(ws_id, model_name=model_name, worst_case_usd=wc)

            def _on_llm_usage(
                purpose: str,
                version_id: str | None,
                model_name: str,
                in_tok: int,
                out_tok: int,
                res_tok: Any,
            ) -> None:
                self.manager.record_llm_usage(
                    ws_id,
                    store,
                    job_id=job_id,
                    version_id=version_id,
                    purpose=purpose,
                    model=model_name,
                    in_tokens=in_tok,
                    out_tokens=out_tok,
                    release_reserved=float(res_tok or 0.0),
                )

            def _on_llm_abort(res_tok: Any) -> None:
                self.manager.release_budget(ws_id, float(res_tok or 0.0))

            adj_calls: list[int] = []
            try:
                batch_res = await ingest_batch(
                    store=store,
                    gateway=handle.gateway,
                    articles=articles_to_run,
                    known_at=known_at,
                    profile=handle.meta.profile,
                    llm=llm,
                    incident_title=handle.meta.name,
                    prompt_version=EXTRACT_PROMPT_VERSION,
                    extract_concurrency=self.extract_concurrency,
                    max_llm_calls=remaining_calls,
                    cancel_check=_cancel_check,
                    on_item_done=_on_item_done,
                    before_llm_call=_before_llm_call,
                    on_llm_usage=_on_llm_usage,
                    on_llm_abort=_on_llm_abort,
                    graph_lock=handle.graph_lock,
                    fail_on_item_error=False,
                )
                used_after_extract = prior_calls + int(batch_res["llm_calls_used"])
                rem_after_extract = (
                    None if max_calls is None else max(0, int(max_calls) - used_after_extract)
                )

                if batch_res["committed"] > 0:
                    await asyncio.to_thread(
                        detect_and_store_discrepancies,
                        store,
                        llm=llm,
                        max_llm_calls=rem_after_extract,
                        calls_used_out=adj_calls,
                        cancel_check=_cancel_check,
                        before_llm_call=_before_llm_call,
                        on_llm_usage=_on_llm_usage,
                        on_llm_abort=_on_llm_abort,
                    )

                total_calls = used_after_extract + (adj_calls[0] if adj_calls else 0)
                finished_now = datetime.now(UTC).isoformat(timespec="seconds")
                if int(batch_res["failed"]) > 0:
                    first_err = next(iter(batch_res["errors"].values()), "One or more items failed.")
                    store.execute(
                        "UPDATE jobs SET status = 'failed', error = ?, llm_calls_used = ?, finished_at = ? "
                        "WHERE job_id = ?",
                        (f"{batch_res['failed']} item(s) failed: {first_err}", total_calls, finished_now, job_id),
                    )
                else:
                    store.execute(
                        "UPDATE jobs SET status = 'committed', error = NULL, llm_calls_used = ?, finished_at = ? "
                        "WHERE job_id = ?",
                        (total_calls, finished_now, job_id),
                    )
                store.commit()
            except UnknownModelPriceError as exc:
                finished_now = datetime.now(UTC).isoformat(timespec="seconds")
                store.execute(
                    "UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE job_id = ?",
                    (f"unknown_model_price: {exc}", finished_now, job_id),
                )
                store.execute(
                    "UPDATE job_items SET status = 'failed', error = COALESCE(error, 'unknown_model_price') "
                    "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
                    (job_id,),
                )
                store.commit()
            except BudgetExceededError:
                finished_now = datetime.now(UTC).isoformat(timespec="seconds")
                store.execute(
                    "UPDATE jobs SET status = 'failed', error = 'budget_exceeded', finished_at = ? WHERE job_id = ?",
                    (finished_now, job_id),
                )
                store.execute(
                    "UPDATE job_items SET status = 'failed', error = COALESCE(error, 'budget_exceeded') "
                    "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
                    (job_id,),
                )
                store.commit()
            except JobCancelledError:
                finished_now = datetime.now(UTC).isoformat(timespec="seconds")
                err_msg = "interrupted" if self._stop_event.is_set() else "cancelled"
                new_status = "failed" if self._stop_event.is_set() else "cancelled"
                store.execute(
                    "UPDATE jobs SET status = ?, error = ?, finished_at = ? WHERE job_id = ?",
                    (new_status, err_msg, finished_now, job_id),
                )
                store.execute(
                    "UPDATE job_items SET status = ?, error = COALESCE(error, ?) "
                    "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
                    (new_status, err_msg, job_id),
                )
                store.commit()
            except Exception as exc:  # noqa: BLE001
                finished_now = datetime.now(UTC).isoformat(timespec="seconds")
                store.execute(
                    "UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE job_id = ?",
                    (f"{type(exc).__name__}: {exc}", finished_now, job_id),
                )
                store.execute(
                    "UPDATE job_items SET status = 'failed', error = COALESCE(error, ?) "
                    "WHERE job_id = ? AND status NOT IN ('committed', 'skipped')",
                    (str(exc), job_id),
                )
                store.commit()
            finally:
                self.manager.remove_pending_job(ws_id, job_id)
