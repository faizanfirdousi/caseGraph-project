"""Phase 2 B2 tests: SSRF-hardened URL fetch, trafilatura draft extraction, and rate limits."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.ingestion.url_fetch import (
    MAX_FETCH_BYTES,
    RobotsDisallowedError,
    SSRFBlockedError,
    URLFetchError,
    fetch_url_draft,
)
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.workspaces.manager import WorkspaceManager

SAMPLE_ARTICLE_HTML = """<!doctype html>
<html>
<head>
  <title>North Basin Spill Update</title>
  <meta property="og:site_name" content="Coastline Post" />
  <meta name="author" content="Alex Rivera" />
  <meta property="article:published_time" content="2026-04-03" />
</head>
<body>
  <article>
    <h1>North Basin Spill Update</h1>
    <p>Emergency crews contained 18 barrels of hydraulic fluid at North Basin dock overnight.</p>
    <p>Port inspectors confirmed vessel traffic resumed shortly after dawn without further leaks.</p>
  </article>
</body>
</html>
"""

SAMPLE_NO_DATE_HTML = """<!doctype html>
<html>
<head><title>Undated Notice</title></head>
<body><article><p>Maintenance crews inspected Berth 3 this morning and cleared cargo cranes.</p></article></body>
</html>
"""


def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def test_b2_valid_fetch_extracts_draft_pins_ip_and_ignores_cookies() -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(404, text="Not found")
        # Verify cookies from prior hops would never be sent
        assert "cookie" not in {k.lower() for k in request.headers}
        return httpx.Response(
            200,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Set-Cookie": "track=secret123; Path=/",
            },
            text=SAMPLE_ARTICLE_HTML,
        )

    transport = httpx.MockTransport(handler)
    draft = fetch_url_draft(
        "https://news.example.org/story/123",
        resolver=_public_resolver,
        transport=transport,
    )

    assert len(seen_requests) == 2
    # Both requests connected strictly to validated IP with Host and SNI preserved
    for req in seen_requests:
        assert req.url.host == "93.184.216.34"
        assert req.headers["host"] == "news.example.org"
        assert req.extensions.get("sni_hostname") == "news.example.org"

    assert draft["title"] == "North Basin Spill Update"
    assert draft["publisher"] == "Coastline Post"
    assert draft["author"] == "Alex Rivera"
    assert draft["published_at"] == "2026-04-03"
    assert draft["canonical_url"] == "https://news.example.org/story/123"
    assert draft["retrieved_at"]
    assert "18 barrels" in draft["body"]


def test_b2_missing_date_leaves_published_at_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=SAMPLE_NO_DATE_HTML)

    draft = fetch_url_draft(
        "https://news.example.org/undated",
        resolver=_public_resolver,
        transport=httpx.MockTransport(handler),
    )
    assert draft["published_at"] == ""
    assert "Maintenance crews" in draft["body"]


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://localhost/secret",
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/decimal-loopback",
        "http://0x7f000001/hex-loopback",
        "http://[::ffff:127.0.0.1]/mapped-v6",
        "http://[::ffff:169.254.169.254]/mapped-metadata",
        "file:///etc/passwd",
        "https://news.example.org:8443/custom-port",
        "http://user:pass@news.example.org/creds",
    ],
)
def test_b2_ssrf_literal_blocks(blocked_url: str) -> None:
    def never_called(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport should never have been reached for blocked URL")

    with pytest.raises(SSRFBlockedError):
        fetch_url_draft(
            blocked_url,
            resolver=_public_resolver,
            transport=httpx.MockTransport(never_called),
        )


def test_b2_ssrf_redirect_to_private_and_too_many_redirects() -> None:
    def handler_priv(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"Location": "http://10.0.0.5/internal"})

    with pytest.raises(SSRFBlockedError):
        fetch_url_draft(
            "https://news.example.org/redir",
            resolver=_public_resolver,
            transport=httpx.MockTransport(handler_priv),
        )

    def handler_loop(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"Location": "https://news.example.org/next"})

    with pytest.raises(URLFetchError, match="Too many redirects"):
        fetch_url_draft(
            "https://news.example.org/start",
            resolver=_public_resolver,
            transport=httpx.MockTransport(handler_loop),
        )


def test_b2_dns_rebinding_and_ipv4_mapped_dns_blocked() -> None:
    # First lookup (for robots.txt) returns public IP; second lookup (for article) rebinds to loopback!
    seq = iter([["93.184.216.34"], ["127.0.0.1"]])

    def rebind_resolver(_host: str, _port: int) -> list[str]:
        return next(seq)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        raise AssertionError("Rebound loopback fetch must be aborted before transport")

    with pytest.raises(SSRFBlockedError):
        fetch_url_draft(
            "https://rebind.example.org/article",
            resolver=rebind_resolver,
            transport=httpx.MockTransport(handler),
        )

    # Resolver returning IPv4-mapped IPv6 private address must be blocked too
    with pytest.raises(SSRFBlockedError):
        fetch_url_draft(
            "https://mapped.example.org/article",
            resolver=lambda _h, _p: ["::ffff:10.1.2.3"],
            transport=httpx.MockTransport(handler),
        )


def test_b2_oversize_stream_wrong_content_type_and_robots_disallow() -> None:
    class OversizeStream(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            chunk = b"A" * (1024 * 1024)
            for _ in range(7):
                yield chunk

    def oversize_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        # No Content-Length header — must enforce 5 MB cap during streaming!
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            stream=OversizeStream(),
        )

    with pytest.raises(URLFetchError, match=str(MAX_FETCH_BYTES)):
        fetch_url_draft(
            "https://huge.example.org/stream",
            resolver=_public_resolver,
            transport=httpx.MockTransport(oversize_handler),
        )

    def wrong_ctype_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/octet-stream"},
            content=b"\x00\x01\x02binary",
        )

    with pytest.raises(URLFetchError, match="Unsupported content-type"):
        fetch_url_draft(
            "https://bin.example.org/file",
            resolver=_public_resolver,
            transport=httpx.MockTransport(wrong_ctype_handler),
        )

    def robots_disallow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain"},
                text="User-agent: *\nDisallow: /private/\n",
            )
        raise AssertionError("Disallowed path should never be fetched")

    with pytest.raises(RobotsDisallowedError):
        fetch_url_draft(
            "https://robots.example.org/private/story",
            resolver=_public_resolver,
            transport=httpx.MockTransport(robots_disallow_handler),
        )


def test_b2_api_fetch_endpoint_non_committing_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=SAMPLE_ARTICLE_HTML)

    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="URL Fetch API", is_default=True).workspace_id

    app = create_app(
        manager=mgr,
        url_resolver=_public_resolver,
        url_transport=httpx.MockTransport(handler),
        fetch_rate_limit=2,
    )
    try:
        with TestClient(app) as client:
            monkeypatch.delenv("CASEGRAPH_INGEST_ENABLED", raising=False)
            assert (
                client.post(
                    f"/workspaces/{ws_id}/ingest/fetch",
                    json={"url": "https://news.example.org/story"},
                ).status_code
                == 403
            )

            monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
            r1 = client.post(
                f"/workspaces/{ws_id}/ingest/fetch",
                json={"url": "https://news.example.org/story"},
            )
            assert r1.status_code == 200
            draft: dict[str, Any] = r1.json()
            assert draft["title"] == "North Basin Spill Update"
            # Fetch MUST NOT commit anything into the workspace DB
            assert client.get(f"/workspaces/{ws_id}/documents").json()["documents"] == []

            # Second fetch within limit succeeds; 3rd hits per-IP rate limit (429)
            assert (
                client.post(
                    f"/workspaces/{ws_id}/ingest/fetch",
                    json={"url": "https://news.example.org/story"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/workspaces/{ws_id}/ingest/fetch",
                    json={"url": "https://news.example.org/story"},
                ).status_code
                == 429
            )
    finally:
        asyncio.run(mgr.close_all())
