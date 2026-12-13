"""Safe bounded PDF text extraction with page numbers and continuous document char offsets (Phase 2 B3)."""

from __future__ import annotations

import concurrent.futures
import io
import time
from typing import Any

import pypdf

from casegraph.ingestion.normalize import normalize_body

MAX_PDF_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 100
DEFAULT_PDF_TIMEOUT_S = 15.0


class PDFExtractError(ValueError):
    """Base error for PDF extraction failures."""


class PDFTooLargeError(PDFExtractError):
    """Raised when a PDF exceeds size (5 MB) or page count (100 pages) caps."""


class PDFValidationError(PDFExtractError):
    """Raised when a PDF is encrypted, corrupt, timed out, or has no extractable text."""


def _extract_sync(raw_bytes: bytes, deadline: float) -> dict[str, Any]:
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise PDFValidationError(f"Unable to parse PDF file: {exc}") from exc

    if reader.is_encrypted:
        raise PDFValidationError("Encrypted PDF files are not supported (remove password protection first).")

    n_pages = len(reader.pages)
    if n_pages == 0:
        raise PDFValidationError("needs OCR: PDF has 0 pages.")
    if n_pages > MAX_PDF_PAGES:
        raise PDFTooLargeError(
            f"PDF has {n_pages} pages, exceeding the {MAX_PDF_PAGES}-page limit."
        )

    non_empty_pages: list[tuple[int, str]] = []
    for idx, page in enumerate(reader.pages, start=1):
        if time.monotonic() > deadline:
            raise PDFValidationError(f"PDF text extraction timed out ({DEFAULT_PDF_TIMEOUT_S}s cap).")
        try:
            raw_text = page.extract_text() or ""
        except Exception as exc:
            raise PDFValidationError(f"Failed extracting text from PDF page {idx}: {exc}") from exc
        norm_page = normalize_body(raw_text)
        if norm_page:
            non_empty_pages.append((idx, norm_page))

    if not non_empty_pages:
        raise PDFValidationError("needs OCR: PDF contains no extractable text.")

    parts: list[str] = []
    page_spans: list[dict[str, int]] = []
    cursor = 0
    for page_num, p_text in non_empty_pages:
        if parts:
            parts.append("\n\n")
            cursor += 2
        start = cursor
        parts.append(p_text)
        cursor += len(p_text)
        page_spans.append({"page": page_num, "char_start": start, "char_end": cursor})

    full_body = "".join(parts)
    meta = reader.metadata
    meta_title = ""
    meta_author = ""
    if meta is not None:
        meta_title = str(getattr(meta, "title", None) or "").strip()
        meta_author = str(getattr(meta, "author", None) or "").strip()

    return {
        "title": meta_title,
        "author": meta_author,
        "body": full_body,
        "page_spans": page_spans,
        "page_count": n_pages,
    }


def extract_pdf_document(
    raw_bytes: bytes,
    *,
    timeout_s: float = DEFAULT_PDF_TIMEOUT_S,
) -> dict[str, Any]:
    """Extract normalized body text and continuous per-page char spans from a PDF."""
    if not raw_bytes:
        raise PDFValidationError("Uploaded PDF file is empty.")
    if len(raw_bytes) > MAX_PDF_BYTES:
        raise PDFTooLargeError(
            f"PDF size ({len(raw_bytes)} bytes) exceeds 5 MB limit ({MAX_PDF_BYTES} bytes)."
        )

    deadline = time.monotonic() + float(timeout_s)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_extract_sync, raw_bytes, deadline)
    try:
        return future.result(timeout=float(timeout_s) + 0.5)
    except concurrent.futures.TimeoutError as exc:
        raise PDFValidationError(f"PDF extraction timed out after {timeout_s}s.") from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
