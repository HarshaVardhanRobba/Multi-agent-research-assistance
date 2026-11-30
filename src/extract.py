# Fetch a web page safely and pull out its main text. Failures become statuses.

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlsplit

import httpx
import trafilatura

from config import Settings
from models import SourceStatus

MAX_REDIRECTS = 5
MIN_CHARS = 200
USER_AGENT = "Mozilla/5.0 (compatible; ResearchAssistant/0.1)"
ALLOWED_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
PAYWALL_HINTS = (
    "subscribe to continue",
    "subscribe to read",
    "subscribers only",
    "for subscribers only",
    "to continue reading",
    "create a free account to continue",
    "sign in to continue reading",
    "this article is for subscribers",
    "you have reached your free article limit",
    "already a subscriber",
)
# A paywall phrase only counts when the readable text is this short; long pages often carry a footer.
PAYWALL_TEXT_LIMIT = 1500


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def is_public_url(url: str) -> bool:
    """SSRF guard: only http(s) URLs whose host resolves to public addresses only."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return False
    try:
        return _ip_is_public(ipaddress.ip_address(host))
    except ValueError:
        pass  # not an IP literal, resolve it
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    addresses = {info[4][0].split("%")[0] for info in infos}
    if not addresses:
        return False
    try:
        return all(_ip_is_public(ipaddress.ip_address(a)) for a in addresses)
    except ValueError:
        return False


@dataclass
class Page:
    url: str
    final_url: str
    status: SourceStatus
    title: str = ""
    text: str = ""
    http_status: Optional[int] = None
    chars: int = 0
    detail: str = ""


def _parse(body: bytes, url: str) -> tuple[str, str]:
    text = trafilatura.extract(body, url=url, include_comments=False, include_tables=True) or ""
    title = ""
    try:
        meta = trafilatura.extract_metadata(body, default_url=url)
        title = (meta.title or "") if meta else ""
    except Exception:
        pass
    return text.strip(), title.strip()


class PageExtractor:
    def __init__(self, settings: Settings, client: Optional[httpx.AsyncClient] = None):
        self.timeout = settings.extraction_timeout_seconds
        self.max_bytes = settings.max_download_bytes
        self.max_chars = settings.max_extracted_chars
        self._client = client
        self._owns_client = client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=False,  # every hop is re-checked by hand
                timeout=httpx.Timeout(self.timeout),
                headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"},
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def fetch(self, url: str) -> Page:
        try:
            # Overall cap too, so a server that drips bytes cannot hold a worker.
            return await asyncio.wait_for(self._fetch(url), timeout=self.timeout * 2)
        except asyncio.TimeoutError:
            return Page(url, url, SourceStatus.TIMEOUT, detail="page took too long")
        except httpx.TimeoutException as exc:
            return Page(url, url, SourceStatus.TIMEOUT, detail=type(exc).__name__)
        except httpx.HTTPError as exc:
            return Page(url, url, SourceStatus.EXTRACTION_FAILED, detail=f"{type(exc).__name__}: {exc}"[:300])
        except Exception as exc:  # a bad page is a status, never a crash
            return Page(url, url, SourceStatus.EXTRACTION_FAILED, detail=f"{type(exc).__name__}: {exc}"[:300])

    async def _fetch(self, url: str) -> Page:
        client = self._get_client()
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            if not await is_public_url(current):
                return Page(url, current, SourceStatus.BLOCKED, detail="not a public http(s) address")
            async with client.stream("GET", current) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        return Page(url, current, SourceStatus.EXTRACTION_FAILED, http_status=resp.status_code,
                                    detail="redirect without location")
                    current = urljoin(current, location)
                    continue
                code = resp.status_code
                if code in (401, 402, 403):
                    return Page(url, current, SourceStatus.PAYWALLED, http_status=code, detail=f"HTTP {code}")
                if code == 429:
                    return Page(url, current, SourceStatus.RATE_LIMITED, http_status=code, detail="HTTP 429")
                if code >= 400:
                    return Page(url, current, SourceStatus.EXTRACTION_FAILED, http_status=code, detail=f"HTTP {code}")
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype and not ctype.startswith(ALLOWED_TYPES):
                    return Page(url, current, SourceStatus.EXTRACTION_FAILED, http_status=code,
                                detail=f"unsupported content type {ctype}")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) >= self.max_bytes:
                        del body[self.max_bytes:]
                        break
                return await self._build(url, current, code, bytes(body))
        return Page(url, current, SourceStatus.EXTRACTION_FAILED, detail=f"more than {MAX_REDIRECTS} redirects")

    async def _build(self, url: str, final_url: str, code: int, body: bytes) -> Page:
        text, title = await asyncio.to_thread(_parse, body, final_url)
        lowered = body[:200_000].decode("utf-8", errors="ignore").lower()
        if len(text) < PAYWALL_TEXT_LIMIT and any(p in lowered for p in PAYWALL_HINTS):
            return Page(url, final_url, SourceStatus.PAYWALLED, title, http_status=code, chars=len(text),
                        detail="paywall text on page")
        if len(text) < MIN_CHARS:
            return Page(url, final_url, SourceStatus.EXTRACTION_FAILED, title, http_status=code, chars=len(text),
                        detail=f"only {len(text)} characters of text")
        text = text[: self.max_chars]
        return Page(url, final_url, SourceStatus.SUCCESS, title, text, http_status=code, chars=len(text))
