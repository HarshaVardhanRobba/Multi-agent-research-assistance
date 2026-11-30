# Optional second source: the arxiv-graphrag service. One cited answer becomes one finding.

from __future__ import annotations

import re
from typing import Any, Optional

import httpx

from config import Settings

ARXIV_ABS = "https://arxiv.org/abs/{doc_id}"
MIN_SNIPPET_CHARS = 40
_CITE = re.compile(r"\s*\[[^\]]*\d{4}\.\d{4,5}[^\]]*\]")  # inline markers like [2405.13002:0]
_HEADER = re.compile(r"^(Title|Authors|Date):\s*(.*)$")


def _first_sentence(text: str) -> str:
    text = _CITE.sub("", text).strip()
    match = re.match(r"(.+?[.!?])(\s|$)", text, flags=re.S)
    return re.sub(r"\s+", " ", (match.group(1) if match else text)).strip()


def _split_passage(text: str) -> tuple[str, str]:
    """Passages start with Title/Authors/Date lines. Return (title, body)."""
    title, body = "", []
    for line in text.splitlines():
        header = _HEADER.match(line.strip())
        if header and not body:
            if header.group(1) == "Title":
                title = header.group(2).strip()
            continue
        body.append(line)
    return title, re.sub(r"\s+", " ", " ".join(body)).strip()


def to_finding(data: dict[str, Any]) -> Optional[dict]:
    """Map a /ask response to {"claim", "snippet", "url", "title"}, or None if it is not usable evidence."""
    if data.get("citations_ok") is not True or data.get("redirected"):
        return None
    passages = {p.get("chunk_id"): p for p in data.get("passages") or [] if isinstance(p, dict)}
    for chunk_id in data.get("citations") or []:
        passage = passages.get(chunk_id)
        if not passage or not passage.get("doc_id"):
            continue
        title, body = _split_passage(passage.get("text") or "")
        snippet = body if len(body) >= MIN_SNIPPET_CHARS else re.sub(r"\s+", " ", passage.get("text") or "").strip()
        claim = _first_sentence(data.get("answer") or "")
        if not claim or len(snippet) < MIN_SNIPPET_CHARS:
            continue
        return {
            "claim": claim,
            "snippet": snippet,
            "url": ARXIV_ABS.format(doc_id=passage["doc_id"]),
            "title": title or f"arXiv {passage['doc_id']}",
        }
    return None


class GraphRAGClient:
    def __init__(self, settings: Settings, client: Optional[httpx.AsyncClient] = None, timeout: float = 30.0):
        self.base = settings.graphrag_url.rstrip("/")
        self.headers = {"X-API-Key": settings.graphrag_token} if settings.graphrag_token else {}
        self.timeout = timeout
        self._client = client

    async def lookup(self, question: str) -> Optional[dict]:
        """Ask the service. Never raises: any problem means no finding."""
        if not self.base:
            return None
        payload = {"question": question[:1000], "top_k": 5, "hops": 2}
        try:
            if self._client is not None:
                resp = await self._client.post(f"{self.base}/ask", json=payload, headers=self.headers,
                                               timeout=self.timeout)
            else:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.post(f"{self.base}/ask", json=payload, headers=self.headers)
            if resp.status_code != 200:
                return None
            return to_finding(resp.json())
        except (httpx.HTTPError, ValueError):
            return None


def make_graphrag(settings: Settings):
    """The lookup to pass to Researcher(graphrag=...), or None when GRAPHRAG_URL is not set."""
    return GraphRAGClient(settings).lookup if settings.graphrag_url else None
