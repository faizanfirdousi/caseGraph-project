"""Phase 2 B3 tests: PDF extraction, continuous offsets/page numbers, scanned/encrypted/page caps."""

from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path
from typing import Any

import pypdf
import pytest
from fastapi.testclient import TestClient
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from casegraph.api.main import create_app
from casegraph.ingestion.pdf_extract import PDFValidationError, extract_pdf_document
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.workspaces.manager import WorkspaceManager


def _make_pdf(pages_text: list[str], *, encrypt_pw: str | None = None, title: str | None = None) -> bytes:
    writer = pypdf.PdfWriter()
    for text in pages_text:
        page = writer.add_blank_page(width=612, height=792)
        if text:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            font_ref = writer._add_object(font)
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
            )
            safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin1"))
            page[NameObject("/Contents")] = writer._add_object(stream)
    if title:
        writer.add_metadata({"/Title": title})
    if encrypt_pw:
        writer.encrypt(encrypt_pw)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class Page2ClaimFakeLLM:
    model = "pdf-fake"

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        if "verdict" in system and "compatible" in system:
            return {"verdict": "compatible", "explanation": "ok"}
        quote = "Page two harbor log counted 22 damaged pallets."
        return {
            "entities": [{"type": "Location", "name": "Harbor Log"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Harbor Log",
                    "predicate": "damaged_pallets",
                    "slot_type": "numeric",
                    "value_raw": "22 damaged pallets",
                    "value_norm": "22",
                    "attributed_to": "Marine Report",
                    "event_time": "2026-04-04",
                    "time_precision": "day",
                    "quote": quote,
                    "confidence": 0.95,
                }
            ],
        }


def _wait_job(client: TestClient, ws_id: str, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/workspaces/{ws_id}/jobs/{job_id}").json()
        if res["status"] in {"committed", "failed", "cancelled"}:
            return res
        time.sleep(0.05)
    raise TimeoutError(f"Job {job_id} timed out")


def test_b3_two_page_pdf_continuous_offsets_and_page_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    pdf_bytes = _make_pdf(
        [
            "Page one summary opens investigation on Pier Nine.",
            "Page two harbor log counted 22 damaged pallets.",
        ],
        title="Marine Inspection PDF",
    )

    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="PDF Case", is_default=True).workspace_id

    app = create_app(manager=mgr, llm_factory=lambda: Page2ClaimFakeLLM())
    try:
        with TestClient(app) as client:
            r_prev = client.post(
                f"/workspaces/{ws_id}/ingest/preview",
                files=[("files", ("marine.pdf", pdf_bytes, "application/pdf"))],
                data={"publisher": "Marine Report", "published_at": "2026-04-04"},
            )
            assert r_prev.status_code == 200
            assert r_prev.json()["can_submit"] is True
            assert r_prev.json()["items"][0]["title"] == "Marine Inspection PDF"

            r_ing = client.post(
                f"/workspaces/{ws_id}/ingest",
                files=[("files", ("marine.pdf", pdf_bytes, "application/pdf"))],
                data={"publisher": "Marine Report", "published_at": "2026-04-04"},
            )
            assert r_ing.status_code == 202
            job = _wait_job(client, ws_id, r_ing.json()["job_id"])
            assert job["status"] == "committed"

            docs = client.get(f"/workspaces/{ws_id}/documents").json()["documents"]
            assert len(docs) == 1
            ver_id = docs[0]["version_id"]

            detail = client.get(f"/workspaces/{ws_id}/documents/{ver_id}").json()
            body = detail["document"]["body"]
            claim = detail["claims"][0]
            assert body[claim["char_start"] : claim["char_end"]] == claim["quote"]

            async def _check_passages() -> None:
                async with mgr.lease(ws_id) as handle:
                    passages = handle.store.execute(
                        "SELECT ordinal, char_start, char_end, text, page FROM passages "
                        "WHERE version_id = ? ORDER BY ordinal ASC",
                        (ver_id,),
                    ).fetchall()
                    assert [int(p["page"]) for p in passages] == [1, 2]
                    for p in passages:
                        assert body[int(p["char_start"]) : int(p["char_end"])] == p["text"]
                    assert int(claim["char_start"]) >= int(passages[1]["char_start"])

            asyncio.run(_check_passages())
    finally:
        asyncio.run(mgr.close_all())


def test_b3_scanned_encrypted_page_cap_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="PDF Rejects", is_default=True).workspace_id

    scanned_pdf = _make_pdf(["", ""])
    encrypted_pdf = _make_pdf(["Secret report line"], encrypt_pw="topsecret")
    too_many_pages_pdf = _make_pdf([f"Page {i} text" for i in range(101)])

    app = create_app(manager=mgr, llm_factory=lambda: Page2ClaimFakeLLM())
    try:
        with TestClient(app) as client:
            # 1. Scanned / no extractable text -> 422 "needs OCR", nothing ingested
            r_scan = client.post(
                f"/workspaces/{ws_id}/ingest",
                files=[("files", ("scan.pdf", scanned_pdf, "application/pdf"))],
                data={"publisher": "Pub", "published_at": "2026-04-04"},
            )
            assert r_scan.status_code == 422
            assert "needs OCR" in r_scan.json()["detail"]["message"]

            # 2. Encrypted PDF -> 422, nothing ingested
            r_enc = client.post(
                f"/workspaces/{ws_id}/ingest",
                files=[("files", ("locked.pdf", encrypted_pdf, "application/pdf"))],
                data={"publisher": "Pub", "published_at": "2026-04-04"},
            )
            assert r_enc.status_code == 422
            assert "encrypted" in r_enc.json()["detail"]["message"].lower()

            # 3. 101 pages > 100 cap -> 413, nothing ingested
            r_cap = client.post(
                f"/workspaces/{ws_id}/ingest",
                files=[("files", ("long.pdf", too_many_pages_pdf, "application/pdf"))],
                data={"publisher": "Pub", "published_at": "2026-04-04"},
            )
            assert r_cap.status_code == 413
            assert client.get(f"/workspaces/{ws_id}/documents").json()["documents"] == []
    finally:
        asyncio.run(mgr.close_all())

    # 4. Extraction timeout enforced cleanly per page
    valid_pdf = _make_pdf(["Hello page one", "Hello page two", "Hello page three"])
    with pytest.raises(PDFValidationError, match="timed out"):
        extract_pdf_document(valid_pdf, timeout_s=0.0)

    def slow_extract_text(_self: Any, *_a: Any, **_kw: Any) -> str:
        time.sleep(0.05)
        return "slow page text"

    monkeypatch.setattr(pypdf.PageObject, "extract_text", slow_extract_text)
    with pytest.raises(PDFValidationError, match="timed out"):
        extract_pdf_document(valid_pdf, timeout_s=0.07)

