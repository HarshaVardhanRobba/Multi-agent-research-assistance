r"""Part 6 offline check: page extractor statuses against a fake web server (no network).

Run from the project root in PowerShell:
    .\.venv\Scripts\python.exe scripts/check_extract_offline.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import asyncio, warnings; warnings.filterwarnings("ignore")
import httpx
from config import Settings
from extract import PageExtractor

ARTICLE = "<html><head><title>T</title></head><body><article><p>" + ("Redis persists data with AOF and RDB snapshots. " * 30) + "</p></article></body></html>"
PAYWALL = "<html><body><p>Short teaser.</p><p>Subscribe to continue reading.</p></body></html>"

def handler(req: httpx.Request):
    p = req.url.path
    if p == "/hop-private": return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
    if p == "/hop-ok": return httpx.Response(301, headers={"location": "/article"})
    if p == "/loop": return httpx.Response(302, headers={"location": "/loop"})
    if p == "/article": return httpx.Response(200, html=ARTICLE)
    if p == "/paywall": return httpx.Response(200, html=PAYWALL)
    if p == "/tiny": return httpx.Response(200, html="<p>hi</p>")
    if p == "/pdf": return httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})
    if p == "/big": return httpx.Response(200, html=ARTICLE * 200)
    if p == "/402": return httpx.Response(402)
    if p == "/slow": raise httpx.ReadTimeout("slow", request=req)
    return httpx.Response(404)

async def main():
    s = Settings.from_env().with_overrides(max_download_bytes=50_000, max_extracted_chars=1000)
    ex = PageExtractor(s, httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False))
    for path in ["hop-private", "hop-ok", "loop", "article", "paywall", "tiny", "pdf", "big", "402", "slow", "nope"]:
        pg = await ex.fetch(f"https://example.com/{path}")
        print(f"{path:12} {pg.status.value:18} {pg.http_status} chars={pg.chars} final={pg.final_url} {pg.detail[:50]}")
asyncio.run(main())
