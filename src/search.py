# Web search. Errors become statuses; nothing here raises to the caller.

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Optional

from models import SourceStatus


@dataclass(frozen=True)
class Hit:
    url: str
    title: str = ""
    snippet: str = ""
    score: float = 0.0


@dataclass
class SearchResult:
    query: str
    status: SourceStatus
    hits: list[Hit] = field(default_factory=list)
    detail: str = ""


def _status_for(exc: Exception) -> SourceStatus:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "usagelimit" in name or "429" in text or "rate limit" in text or "too many requests" in text:
        return SourceStatus.RATE_LIMITED
    if "timeout" in name or "timed out" in text:
        return SourceStatus.TIMEOUT
    return SourceStatus.SEARCH_FAILED


class TavilySearch:
    def __init__(self, api_key: str, client: Optional[Any] = None, timeout: float = 20.0, grace: float = 5.0):
        self.api_key = api_key
        self.timeout = timeout  # passed to Tavily
        self.grace = grace  # extra wait on top, in case the client ignores its own timeout
        self._client = client  # created lazily, so constructing this never touches the network

    def _get_client(self):
        if self._client is None:
            from tavily import TavilyClient

            self._client = TavilyClient(api_key=self.api_key)
        return self._client

    @staticmethod
    def _hits(raw: Any, max_results: int) -> list[Hit]:
        results = raw.get("results", []) if isinstance(raw, dict) else []
        hits = []
        for r in results or []:
            if not isinstance(r, dict) or not r.get("url"):
                continue  # a result without a URL cannot be fetched or cited
            try:
                score = float(r.get("score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            hits.append(Hit(url=str(r["url"]), title=r.get("title") or "", snippet=r.get("content") or "", score=score))
        return hits[:max_results]

    async def search(self, query: str, max_results: int) -> SearchResult:
        if self._client is None and not self.api_key:
            return SearchResult(query, SourceStatus.SEARCH_FAILED, detail="TAVILY_API_KEY is not set")
        limit = self.timeout + self.grace
        try:
            client = self._get_client()
            # The Tavily client is blocking, so it runs in a worker thread.
            raw = await asyncio.wait_for(
                asyncio.to_thread(
                    client.search,
                    query,
                    max_results=max_results,
                    search_depth="basic",
                    timeout=self.timeout,
                ),
                timeout=limit,
            )
            hits = self._hits(raw, max_results)
        except asyncio.TimeoutError:
            return SearchResult(query, SourceStatus.TIMEOUT, detail=f"search took over {limit:g}s")
        except Exception as exc:  # never raise to the caller
            return SearchResult(query, _status_for(exc), detail=f"{type(exc).__name__}: {exc}"[:300])
        if not hits:
            return SearchResult(query, SourceStatus.NO_RESULTS)
        return SearchResult(query, SourceStatus.SUCCESS, hits)
