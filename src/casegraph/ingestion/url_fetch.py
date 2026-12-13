"""SSRF-hardened URL fetcher and trafilatura article extractor (Phase 2 B2)."""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
import trafilatura
from dateutil.parser import isoparse

from casegraph.ingestion.normalize import normalize_body

CASEGRAPH_USER_AGENT = "CaseGraphFetcher/0.2 (+https://github.com/casegraph)"
CASEGRAPH_ROBOTS_TOKEN = "CaseGraphFetcher"
MAX_REDIRECTS = 5
TOTAL_TIMEOUT_S = 10.0
MAX_FETCH_BYTES = 5 * 1024 * 1024
ALLOWED_PORTS = frozenset({80, 443})
ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$")

ResolverFn = Callable[[str, int], list[str]]


class URLFetchError(ValueError):
    """Base error raised when fetching or extracting an external URL fails."""


class SSRFBlockedError(URLFetchError):
    """Raised when a URL resolves to a blocked scheme, port, host, or IP range."""


class RobotsDisallowedError(URLFetchError):
    """Raised when the target site's robots.txt disallows fetching the URL."""


class RateLimitExceededError(RuntimeError):
    """Raised when per-IP URL fetch rate limit is exceeded."""


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding window rate limiter (default 10 req / 60s)."""

    def __init__(self, *, max_requests: int = 10, window_seconds: float = 60.0) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = float(window_seconds)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check_and_record(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                raise RateLimitExceededError(
                    f"Rate limit exceeded: max {self.max_requests} URL fetches per {int(self.window_seconds)}s."
                )
            q.append(now)


def _check_ip_allowed(raw_ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Validate that an IP address is strictly global/public (IPv4 & IPv6, incl. mapped IPv4)."""
    cleaned = raw_ip.strip().strip("[]").split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise SSRFBlockedError(f"Unparseable IP address {raw_ip!r}.") from exc

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        _check_ip_allowed(str(ip_obj.ipv4_mapped))
        # Fall through also validates outer IPv6

    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
    ):
        raise SSRFBlockedError(f"Blocked non-public IP address: {ip_obj}.")

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in CGNAT_NET or not ip_obj.is_global:
            raise SSRFBlockedError(f"Blocked non-global IPv4 address: {ip_obj}.")
    elif not ip_obj.is_global:
        raise SSRFBlockedError(f"Blocked non-global IPv6 address: {ip_obj}.")

    return ip_obj


def _try_parse_obfuscated_ipv4(hostname: str) -> str | None:
    """Decode decimal/hex/octal/short IPv4 host forms like 2130706433 or 0x7f000001."""
    if not hostname:
        return None
    # Strip trailing dot if present
    host = hostname.rstrip(".")
    # Match plain integer (decimal), hex integer, or all-numeric/octal dotted segments
    if re.fullmatch(r"(?:\d+|0x[0-9a-f]+)(?:\.(?:\d+|0x[0-9a-f]+)){0,3}", host, re.IGNORECASE):
        try:
            packed = socket.inet_aton(host)
            return str(ipaddress.IPv4Address(packed))
        except OSError as exc:
            raise SSRFBlockedError(f"Invalid numeric host literal {hostname!r}.") from exc
    return None


def validate_url_target(raw_url: str) -> tuple[str, str, int, str]:
    """Validate scheme, port, credentials, and obvious local/numeric hostnames.

    Returns ``(scheme, hostname, port, normalized_url)``.
    """
    if not isinstance(raw_url, str):
        raise SSRFBlockedError("URL must be a string.")
    url = raw_url.strip()
    if not url or len(url) > 2048:
        raise SSRFBlockedError("URL must be between 1 and 2048 characters.")
    if any(ord(ch) <= 32 for ch in url):
        raise SSRFBlockedError("URL must not contain spaces or control characters.")

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFBlockedError(f"Unsupported URL scheme {scheme!r}; only http and https are allowed.")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("URLs with embedded credentials are not allowed.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFBlockedError("URL is missing a hostname.")

    port = parsed.port if parsed.port is not None else (80 if scheme == "http" else 443)
    if port not in ALLOWED_PORTS:
        raise SSRFBlockedError(f"Blocked port {port}; only ports 80 and 443 are allowed.")

    if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise SSRFBlockedError(f"Blocked local/internal hostname: {hostname!r}.")

    obf_ip = _try_parse_obfuscated_ipv4(hostname)
    if obf_ip is not None:
        _check_ip_allowed(obf_ip)

    # Reject literal forbidden IPs immediately even before DNS resolution
    if ":" in hostname or obf_ip is not None:
        candidate = obf_ip or hostname
        _check_ip_allowed(candidate)
    return scheme, hostname, port, url


def default_dns_resolver(host: str, port: int) -> list[str]:
    """Resolve host via OS getaddrinfo and return unique IP strings."""
    obf = _try_parse_obfuscated_ipv4(host)
    if obf is not None:
        return [obf]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise URLFetchError(f"DNS lookup failed for {host!r}: {exc}") from exc
    ips: list[str] = []
    for _fam, _type, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if ip_str not in ips:
            ips.append(ip_str)
    if not ips:
        raise URLFetchError(f"DNS returned no addresses for {host!r}.")
    return ips


def _resolve_and_pin_ip(host: str, port: int, resolver: ResolverFn) -> str:
    ips = resolver(host, port)
    if not ips:
        raise SSRFBlockedError(f"No IP addresses resolved for {host!r}.")
    validated: list[str] = []
    for ip_str in ips:
        ip_obj = _check_ip_allowed(ip_str)
        validated.append(str(ip_obj))
    return validated[0]


def _build_pinned_url(parsed_url: Any, pinned_ip: str, port: int) -> str:
    host_part = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    default_port = 80 if parsed_url.scheme.lower() == "http" else 443
    netloc = host_part if port == default_port else f"{host_part}:{port}"
    path = parsed_url.path or "/"
    query = f"?{parsed_url.query}" if parsed_url.query else ""
    return f"{parsed_url.scheme.lower()}://{netloc}{path}{query}"


def _guarded_get(
    url: str,
    *,
    resolver: ResolverFn,
    transport: httpx.BaseTransport | None,
    deadline: float,
    max_bytes: int,
    allowed_content_types: frozenset[str] | None,
) -> tuple[int, str, str, bytes]:
    """Perform an SSRF-safe GET with manual redirects, pinned IP connections, and streaming byte cap."""
    current_url = url
    client_kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "trust_env": False,
        "verify": True,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        for hop in range(MAX_REDIRECTS + 1):
            scheme, hostname, port, normalized = validate_url_target(current_url)
            pinned_ip = _resolve_and_pin_ip(hostname, port, resolver)
            parsed = urlparse(normalized)
            pinned_url = _build_pinned_url(parsed, pinned_ip, port)

            default_port = 80 if scheme == "http" else 443
            orig_netloc = hostname if port == default_port else f"{hostname}:{port}"

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise URLFetchError("URL fetch timed out (10s limit exceeded).")

            headers = {
                "Host": orig_netloc,
                "User-Agent": CASEGRAPH_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
            }
            extensions: dict[str, Any] = {}
            if scheme == "https":
                extensions["sni_hostname"] = hostname

            with client.stream(
                "GET",
                pinned_url,
                headers=headers,
                extensions=extensions,
                timeout=min(remaining, TOTAL_TIMEOUT_S),
            ) as resp:
                # Clear cookies every hop so cookies are never stored or forwarded across redirects.
                client.cookies.clear()
                status = int(resp.status_code)
                if status in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location", "").strip()
                    if not location:
                        raise URLFetchError(f"Redirect HTTP {status} missing Location header.")
                    if hop >= MAX_REDIRECTS:
                        raise URLFetchError(f"Too many redirects (max {MAX_REDIRECTS}).")
                    current_url = urljoin(normalized, location)
                    continue

                if status >= 400:
                    return status, normalized, (resp.headers.get("content-type") or ""), b""

                raw_ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if allowed_content_types is not None and raw_ctype not in allowed_content_types:
                    raise URLFetchError(
                        f"Unsupported content-type {raw_ctype or 'missing'!r}; expected HTML or plain text."
                    )

                cl_hdr = resp.headers.get("content-length")
                if cl_hdr is not None:
                    try:
                        if int(cl_hdr) > max_bytes:
                            raise URLFetchError(f"Response Content-Length ({cl_hdr}) exceeds 5 MB limit.")
                    except ValueError:
                        pass

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    if time.monotonic() > deadline:
                        raise URLFetchError("URL fetch timed out while reading response body.")
                    total += len(chunk)
                    if total > max_bytes:
                        raise URLFetchError(f"Response body exceeds {max_bytes} byte cap.")
                    chunks.append(chunk)
                return status, normalized, raw_ctype, b"".join(chunks)

    raise URLFetchError("Exceeded maximum redirect hops.")


def _check_robots_txt(
    target_url: str,
    *,
    resolver: ResolverFn,
    transport: httpx.BaseTransport | None,
    deadline: float,
) -> None:
    parsed = urlparse(target_url)
    scheme = parsed.scheme.lower()
    port = parsed.port if parsed.port is not None else (80 if scheme == "http" else 443)
    default_port = 80 if scheme == "http" else 443
    netloc = parsed.hostname or ""
    if port != default_port:
        netloc = f"{netloc}:{port}"
    robots_url = f"{scheme}://{netloc}/robots.txt"

    status, _final_url, _ctype, body = _guarded_get(
        robots_url,
        resolver=resolver,
        transport=transport,
        deadline=deadline,
        max_bytes=512 * 1024,
        allowed_content_types=None,
    )
    if status == 200 and body:
        rp = RobotFileParser()
        rp.parse(body.decode("utf-8", errors="replace").splitlines())
        if not rp.can_fetch(CASEGRAPH_ROBOTS_TOKEN, target_url):
            raise RobotsDisallowedError(f"robots.txt disallows fetching {target_url!r}.")


def _normalize_extracted_date(raw_date: Any) -> str:
    if not isinstance(raw_date, str):
        return ""
    s = raw_date.strip()
    if not s or not ISO_DATE_RE.match(s):
        return ""
    try:
        isoparse(s)
        return s
    except ValueError:
        return ""


def fetch_url_draft(
    raw_url: str,
    *,
    resolver: ResolverFn = default_dns_resolver,
    transport: httpx.BaseTransport | None = None,
    respect_robots: bool = True,
    timeout_s: float = TOTAL_TIMEOUT_S,
) -> dict[str, Any]:
    """Safely fetch an external article URL and return an editable draft without writing to the workspace."""
    _scheme, _hostname, _port, normalized_url = validate_url_target(raw_url)
    deadline = time.monotonic() + float(timeout_s)

    if respect_robots:
        _check_robots_txt(
            normalized_url,
            resolver=resolver,
            transport=transport,
            deadline=deadline,
        )

    status, final_url, content_type, raw_bytes = _guarded_get(
        normalized_url,
        resolver=resolver,
        transport=transport,
        deadline=deadline,
        max_bytes=MAX_FETCH_BYTES,
        allowed_content_types=ALLOWED_CONTENT_TYPES,
    )
    if status >= 400:
        raise URLFetchError(f"Remote server returned HTTP {status} for {final_url}.")

    retrieved_at = datetime.now(UTC).isoformat(timespec="seconds")
    decoded = raw_bytes.decode("utf-8", errors="replace")
    final_host = (urlparse(final_url).hostname or "").strip()

    if content_type == "text/plain":
        body = normalize_body(decoded)
        if not body:
            raise URLFetchError("Fetched text/plain document had an empty body.")
        return {
            "title": "",
            "publisher": final_host,
            "author": "",
            "published_at": "",
            "canonical_url": final_url,
            "final_url": final_url,
            "retrieved_at": retrieved_at,
            "content_type": content_type,
            "body": body,
        }

    doc = trafilatura.bare_extraction(
        decoded,
        url=final_url,
        with_metadata=True,
        include_comments=False,
        favor_precision=True,
    )
    title = ""
    publisher = final_host
    author = ""
    published_at = ""
    canonical_url = final_url
    body_raw = ""

    if doc is not None:
        title = (getattr(doc, "title", None) or "").strip()
        publisher = (getattr(doc, "sitename", None) or final_host).strip()
        author = (getattr(doc, "author", None) or "").strip()
        published_at = _normalize_extracted_date(getattr(doc, "date", None))
        doc_url = (getattr(doc, "url", None) or "").strip()
        if doc_url.startswith(("http://", "https://")):
            try:
                validate_url_target(doc_url)
                canonical_url = doc_url
            except SSRFBlockedError:
                canonical_url = final_url
        body_raw = (getattr(doc, "text", None) or "").strip()

    body = normalize_body(body_raw)
    if not body:
        raise URLFetchError("Could not extract article text from fetched HTML page.")

    return {
        "title": title,
        "publisher": publisher,
        "author": author,
        "published_at": published_at,
        "canonical_url": canonical_url,
        "final_url": final_url,
        "retrieved_at": retrieved_at,
        "content_type": content_type,
        "body": body,
    }
