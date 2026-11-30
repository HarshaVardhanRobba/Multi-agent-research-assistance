"""SSRF guard and page extraction in src/extract.py.

The autouse no_network fixture (conftest.py) stays on. DNS is patched per test,
and every HTTP response comes from httpx.MockTransport, so no real connection opens.
"""

import socket

import httpx
import pytest

import extract
from config import Settings
from extract import MAX_REDIRECTS, MIN_CHARS, PAYWALL_HINTS, PageExtractor, _parse, is_public_url
from models import SourceStatus

PUBLIC_IP = "93.184.215.14"
PRIVATE_IP = "10.1.2.3"

# Hostnames the fake DNS knows about. Anything else "does not resolve".
DNS = {
    "public.example": [PUBLIC_IP],
    "news.example": [PUBLIC_IP],
    "other.example": ["93.184.215.15"],
    "intranet.example": [PRIVATE_IP],
    "mixed.example": [PUBLIC_IP, "192.168.0.10"],  # one bad answer is enough to refuse
    "v6private.example": ["fd00::1"],
}


@pytest.fixture
def fake_dns(monkeypatch):
    """Patch socket.getaddrinfo (used by the event loop's resolver) with a fixed table."""
    lookups: list[str] = []

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        lookups.append(host)
        if host not in DNS:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        out = []
        for ip in DNS[host]:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port or 0, 0, 0) if fam == socket.AF_INET6 else (ip, port or 0)
            out.append((fam, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return lookups


ARTICLE_BODY = " ".join(
    f"Paragraph sentence {i} explains how Redis persistence works with append-only files and snapshots."
    for i in range(40)
)
ARTICLE_HTML = f"""<!doctype html>
<html><head><title>Redis Persistence Explained</title></head>
<body>
  <nav><a href="/">Home</a> | <a href="/about">About us</a> | <a href="/login">Log in</a></nav>
  <script>var secretTrackingValue = "SCRIPT_SHOULD_NOT_APPEAR";</script>
  <article><h1>Redis Persistence Explained</h1><p>{ARTICLE_BODY}</p></article>
  <footer>Copyright footer text</footer>
</body></html>"""


class Server:
    """A tiny fake web server behind httpx.MockTransport. Records every request it serves."""

    def __init__(self, routes):
        self.routes = routes
        self.requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        route = self.routes.get(request.url.path)
        if route is None:
            return httpx.Response(404, text="not found")
        return route(request) if callable(route) else route


def extractor(server: Server, **settings) -> PageExtractor:
    s = Settings().with_overrides(**settings) if settings else Settings()
    client = httpx.AsyncClient(transport=httpx.MockTransport(server.handler), follow_redirects=False)
    return PageExtractor(s, client)


def html(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, html=body)


def redirect(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


# ── is_public_url ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8000/admin",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "http://[::1]/",
        "http://0.0.0.0/",
        "http://[::ffff:127.0.0.1]/",  # IPv4-mapped loopback
        "http://100.64.0.1/",  # carrier-grade NAT, not global
    ],
)
async def test_private_ip_literals_rejected(fake_dns, url):
    assert await is_public_url(url) is False


async def test_localhost_rejected(fake_dns):
    assert await is_public_url("http://localhost/") is False  # not in the fake table, so it cannot resolve publicly


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://public.example/file", "gopher://public.example/",
                                 "javascript:alert(1)", "public.example/no-scheme", ""])
async def test_non_http_schemes_rejected(fake_dns, url):
    assert await is_public_url(url) is False


@pytest.mark.parametrize("host", ["intranet.example", "mixed.example", "v6private.example"])
async def test_hostname_resolving_to_private_address_rejected(fake_dns, host):
    assert await is_public_url(f"https://{host}/page") is False
    assert host in fake_dns  # the guard really asked DNS


async def test_hostname_resolving_to_public_address_accepted(fake_dns):
    assert await is_public_url("https://public.example/page") is True


async def test_public_ip_literal_accepted_without_dns(fake_dns):
    assert await is_public_url(f"http://{PUBLIC_IP}/") is True
    assert fake_dns == []


async def test_unresolvable_hostname_rejected_without_crashing(fake_dns):
    assert await is_public_url("https://does-not-exist.example/") is False


async def test_localhost_with_real_style_dns_rejected(monkeypatch):
    def getaddrinfo(host, port, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    assert await is_public_url("http://localhost/") is False


# ── fetch(): blocking ────────────────────────────────────────────────────


async def test_private_url_blocked_without_download(fake_dns):
    server = Server({"/": html(ARTICLE_HTML)})
    page = await extractor(server).fetch("http://169.254.169.254/")
    assert page.status is SourceStatus.BLOCKED
    assert server.requests == []


async def test_redirect_to_metadata_address_blocked(fake_dns):
    server = Server({"/start": redirect("http://169.254.169.254/latest/meta-data/")})
    page = await extractor(server).fetch("https://public.example/start")
    assert page.status is SourceStatus.BLOCKED
    assert page.final_url == "http://169.254.169.254/latest/meta-data/"
    assert server.requests == ["https://public.example/start"]  # the private hop was never requested


async def test_redirect_to_private_hostname_blocked(fake_dns):
    server = Server({"/start": redirect("https://intranet.example/secret")})
    page = await extractor(server).fetch("https://public.example/start")
    assert page.status is SourceStatus.BLOCKED
    assert len(server.requests) == 1


async def test_public_redirect_followed(fake_dns):
    server = Server({"/old": redirect("/new", 301), "/new": html(ARTICLE_HTML)})
    page = await extractor(server).fetch("https://public.example/old")
    assert page.status is SourceStatus.SUCCESS
    assert page.final_url == "https://public.example/new"


async def test_redirect_loop_ends_with_error(fake_dns):
    server = Server({"/loop": redirect("/loop")})
    page = await extractor(server).fetch("https://public.example/loop")
    assert page.status is SourceStatus.EXTRACTION_FAILED
    assert "redirect" in page.detail
    assert len(server.requests) == MAX_REDIRECTS + 1


async def test_too_many_hops_ends_with_error(fake_dns):
    hops = MAX_REDIRECTS + 2
    routes = {f"/hop{i}": redirect(f"/hop{i + 1}") for i in range(hops)}
    routes[f"/hop{hops}"] = html(ARTICLE_HTML)
    server = Server(routes)
    page = await extractor(server).fetch("https://public.example/hop0")
    assert page.status is SourceStatus.EXTRACTION_FAILED
    assert len(server.requests) == MAX_REDIRECTS + 1


async def test_redirect_without_location_is_error(fake_dns):
    server = Server({"/r": httpx.Response(302)})
    page = await extractor(server).fetch("https://public.example/r")
    assert page.status is SourceStatus.EXTRACTION_FAILED
    assert page.http_status == 302


# ── fetch(): status mapping ──────────────────────────────────────────────


@pytest.mark.parametrize("code", [401, 402, 403])
async def test_auth_and_payment_codes_are_paywalled(fake_dns, code):
    server = Server({"/p": html("<p>nope</p>", code)})
    page = await extractor(server).fetch("https://news.example/p")
    assert page.status is SourceStatus.PAYWALLED
    assert page.http_status == code


@pytest.mark.parametrize("hint", PAYWALL_HINTS)
async def test_paywall_phrase_is_paywalled(fake_dns, hint):
    body = f"<html><body><article><p>A short teaser paragraph.</p><p>{hint.title()}</p></article></body></html>"
    server = Server({"/a": html(body)})
    page = await extractor(server).fetch("https://news.example/a")
    assert page.status is SourceStatus.PAYWALLED
    assert page.http_status == 200


async def test_paywall_phrase_on_long_article_is_not_paywalled(fake_dns):
    # Source behaviour: a hint only counts when the readable text is short, so a footer cannot hide a real article.
    body = ARTICLE_HTML.replace("Copyright footer text", "Already a subscriber? Log in.")
    page = await extractor(Server({"/a": html(body)})).fetch("https://news.example/a")
    assert page.status is SourceStatus.SUCCESS


async def test_429_is_rate_limited(fake_dns):
    page = await extractor(Server({"/a": html("slow down", 429)})).fetch("https://public.example/a")
    assert page.status is SourceStatus.RATE_LIMITED
    assert page.http_status == 429


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_timeout_is_timeout(fake_dns, error):
    def slow(request):
        raise error("too slow", request=request)

    page = await extractor(Server({"/a": slow})).fetch("https://public.example/a")
    assert page.status is SourceStatus.TIMEOUT


async def test_connection_error_is_extraction_failed(fake_dns):
    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    page = await extractor(Server({"/a": refused})).fetch("https://public.example/a")
    assert page.status is SourceStatus.EXTRACTION_FAILED


@pytest.mark.parametrize("code", [400, 404, 410, 418, 500, 502, 503])
async def test_other_errors_are_extraction_failed_with_status(fake_dns, code):
    page = await extractor(Server({"/a": html("error", code)})).fetch("https://public.example/a")
    assert page.status is SourceStatus.EXTRACTION_FAILED
    assert page.http_status == code
    assert str(code) in page.detail


async def test_unsupported_content_type_is_extraction_failed(fake_dns):
    pdf = httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})
    page = await extractor(Server({"/a.pdf": pdf})).fetch("https://public.example/a.pdf")
    assert page.status is SourceStatus.EXTRACTION_FAILED
    assert "application/pdf" in page.detail


# ── fetch(): text ────────────────────────────────────────────────────────


async def test_short_text_is_extraction_failed(fake_dns):
    page = await extractor(Server({"/a": html("<html><body><p>Too short to use.</p></body></html>")})).fetch(
        "https://public.example/a"
    )
    assert page.status is SourceStatus.EXTRACTION_FAILED
    assert page.chars < MIN_CHARS


def test_min_chars_is_200():
    assert MIN_CHARS == 200


async def test_good_article_success_with_title_and_text(fake_dns):
    page = await extractor(Server({"/a": html(ARTICLE_HTML)})).fetch("https://public.example/a")
    assert page.status is SourceStatus.SUCCESS
    assert page.http_status == 200
    assert page.title == "Redis Persistence Explained"
    assert "append-only files" in page.text
    assert "SCRIPT_SHOULD_NOT_APPEAR" not in page.text
    assert page.chars == len(page.text)


async def test_text_truncated_to_max_chars(fake_dns):
    page = await extractor(Server({"/a": html(ARTICLE_HTML)}), max_extracted_chars=500).fetch("https://public.example/a")
    assert page.status is SourceStatus.SUCCESS
    assert len(page.text) == 500
    assert page.chars == 500


async def test_large_download_is_cut_off_not_refused(fake_dns, monkeypatch):
    # Source behaviour: the body is read up to max_download_bytes, the rest is dropped, and parsing goes ahead.
    seen: list[int] = []
    real_parse = extract._parse

    def spy(body, url):
        seen.append(len(body))
        return real_parse(body, url)

    monkeypatch.setattr(extract, "_parse", spy)
    big = ARTICLE_HTML.replace("</article>", "<p>" + "padding text " * 20_000 + "</p></article>")
    assert len(big.encode()) > 100_000
    page = await extractor(Server({"/a": html(big)}), max_download_bytes=8_000).fetch("https://public.example/a")
    assert seen == [8_000]
    assert page.status is SourceStatus.SUCCESS


# ── _parse ───────────────────────────────────────────────────────────────


def test_parse_extracts_article_not_script_or_nav():
    text, title = _parse(ARTICLE_HTML.encode(), "https://public.example/a")
    assert title == "Redis Persistence Explained"
    assert "Paragraph sentence 0 explains how Redis persistence works" in text
    assert "SCRIPT_SHOULD_NOT_APPEAR" not in text
    assert "secretTrackingValue" not in text
    assert "About us" not in text


def test_parse_empty_body():
    assert _parse(b"", "https://public.example/a") == ("", "")
