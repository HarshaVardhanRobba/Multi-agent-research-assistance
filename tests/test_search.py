"""TavilySearch in src/search.py, with a fake client. The real Tavily service is never called."""

import asyncio
import time

import pytest

import search
from models import SourceStatus
from search import Hit, SearchResult, TavilySearch


class FakeClient:
    """Same method the source calls: client.search(query, max_results=..., search_depth=..., timeout=...)."""

    def __init__(self, results=None, raises=None, delay=0.0, raw=None):
        self.results = results or []
        self.raises = raises
        self.delay = delay
        self.raw = raw
        self.calls: list[tuple[str, dict]] = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        if self.delay:
            time.sleep(self.delay)  # blocking on purpose, like the real client
        if self.raises is not None:
            raise self.raises
        if self.raw is not None:
            return self.raw
        return {"query": query, "results": self.results}


def result(i: int, **kw) -> dict:
    data = {"url": f"https://example.org/{i}", "title": f"Title {i}", "content": f"Snippet {i}", "score": 0.9 - i / 10}
    data.update(kw)
    return data


# Error classes named like the ones Tavily raises, so the name-based branch is exercised.
class UsageLimitExceededError(Exception):
    pass


class ReadTimeout(Exception):
    pass


# ── Success and empty ────────────────────────────────────────────────────


async def test_three_results_become_three_hits():
    client = FakeClient([result(1), result(2), result(3)])
    res = await TavilySearch("unused", client=client).search("redis persistence", 5)
    assert isinstance(res, SearchResult)
    assert res.status is SourceStatus.SUCCESS
    assert res.query == "redis persistence"
    assert len(res.hits) == 3
    assert all(isinstance(h, Hit) for h in res.hits)
    assert [h.url for h in res.hits] == ["https://example.org/1", "https://example.org/2", "https://example.org/3"]
    assert [h.title for h in res.hits] == ["Title 1", "Title 2", "Title 3"]
    assert res.hits[0].snippet == "Snippet 1"
    assert res.hits[0].score == pytest.approx(0.8)


async def test_empty_results_give_no_results():
    res = await TavilySearch("unused", client=FakeClient([])).search("nothing", 3)
    assert res.status is SourceStatus.NO_RESULTS
    assert res.hits == []


@pytest.mark.parametrize("raw", [{}, {"results": None}, None, "not a dict", {"results": ["junk", 3]}])
async def test_malformed_response_gives_no_results(raw):
    client = FakeClient(raw=raw if raw is not None else {})
    if raw is None:
        client.search = lambda q, **kw: None  # type: ignore[method-assign]
    res = await TavilySearch("unused", client=client).search("q", 3)
    assert res.status is SourceStatus.NO_RESULTS


def test_max_results_passed_through():
    client = FakeClient([result(1)])
    asyncio.run(TavilySearch("unused", client=client).search("q", 7))
    query, kwargs = client.calls[0]
    assert query == "q"
    assert kwargs["max_results"] == 7


async def test_hits_capped_at_max_results_even_if_client_returns_more():
    client = FakeClient([result(i) for i in range(6)])
    res = await TavilySearch("unused", client=client).search("q", 2)
    assert len(res.hits) == 2


# ── Missing URLs: dropped ────────────────────────────────────────────────


async def test_results_without_url_are_dropped():
    client = FakeClient([result(1), result(2, url=""), {"title": "no url key"}, result(3, url=None), result(4)])
    res = await TavilySearch("unused", client=client).search("q", 10)
    assert [h.url for h in res.hits] == ["https://example.org/1", "https://example.org/4"]


async def test_only_url_less_results_give_no_results():
    res = await TavilySearch("unused", client=FakeClient([result(1, url="")])).search("q", 3)
    assert res.status is SourceStatus.NO_RESULTS


async def test_missing_title_and_bad_score_tolerated():
    client = FakeClient([{"url": "https://example.org/x", "score": "high"}])
    res = await TavilySearch("unused", client=client).search("q", 3)
    assert res.hits == [Hit(url="https://example.org/x", title="", snippet="", score=0.0)]


# ── Error classification: every branch of _status_for ────────────────────


@pytest.mark.parametrize(
    "exc, expected",
    [
        (UsageLimitExceededError("plan limit"), SourceStatus.RATE_LIMITED),  # by class name
        (RuntimeError("HTTP 429 from upstream"), SourceStatus.RATE_LIMITED),  # by "429"
        (RuntimeError("Rate limit exceeded"), SourceStatus.RATE_LIMITED),  # by "rate limit"
        (RuntimeError("Too Many Requests"), SourceStatus.RATE_LIMITED),  # by "too many requests"
        (ReadTimeout("slow"), SourceStatus.TIMEOUT),  # by class name
        (RuntimeError("connection timed out"), SourceStatus.TIMEOUT),  # by "timed out"
        (ValueError("bad request"), SourceStatus.SEARCH_FAILED),
        (ConnectionError("refused"), SourceStatus.SEARCH_FAILED),
        (KeyError("x"), SourceStatus.SEARCH_FAILED),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v.value,
)
async def test_errors_map_to_statuses_and_never_raise(exc, expected):
    res = await TavilySearch("unused", client=FakeClient(raises=exc)).search("q", 3)
    assert res.status is expected
    assert res.hits == []
    assert type(exc).__name__ in res.detail


async def test_real_tavily_usage_limit_error_is_rate_limited():
    from tavily.errors import UsageLimitExceededError as RealUsageLimit

    res = await TavilySearch("unused", client=FakeClient(raises=RealUsageLimit("limit"))).search("q", 3)
    assert res.status is SourceStatus.RATE_LIMITED


async def test_client_slower_than_limit_gives_timeout():
    client = FakeClient([result(1)], delay=0.5)
    res = await TavilySearch("unused", client=client, timeout=0.05, grace=0.05).search("q", 3)
    assert res.status is SourceStatus.TIMEOUT


async def test_no_key_and_no_client_gives_search_failed():
    res = await TavilySearch("").search("q", 3)
    assert res.status is SourceStatus.SEARCH_FAILED
    assert "TAVILY_API_KEY" in res.detail


# ── Does not block the event loop ────────────────────────────────────────


async def test_blocking_client_runs_off_the_event_loop():
    client = FakeClient([result(1)], delay=0.3)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    res = await TavilySearch("unused", client=client).search("q", 3)
    task.cancel()
    assert res.status is SourceStatus.SUCCESS
    assert ticks >= 10  # the loop kept running while the client slept for 0.3s


async def test_concurrent_searches_overlap():
    clients = [FakeClient([result(1)], delay=0.3) for _ in range(3)]
    start = time.perf_counter()
    results = await asyncio.gather(*(TavilySearch("unused", client=c).search("q", 1) for c in clients))
    assert all(r.status is SourceStatus.SUCCESS for r in results)
    assert time.perf_counter() - start < 0.8  # three 0.3s calls in parallel, not 0.9s in a row


# ── Lazy client ──────────────────────────────────────────────────────────


async def test_client_created_only_when_search_is_used(monkeypatch):
    import tavily

    created: list[str] = []

    class RecordingTavilyClient(FakeClient):
        def __init__(self, api_key):
            created.append(api_key)
            super().__init__([result(1)])

    monkeypatch.setattr(tavily, "TavilyClient", RecordingTavilyClient)

    s = TavilySearch("tvly-test-key")
    assert created == []  # constructing makes no client and no network call

    res = await s.search("q", 1)
    assert created == ["tvly-test-key"]
    assert res.status is SourceStatus.SUCCESS

    await s.search("q", 1)
    assert created == ["tvly-test-key"]  # reused, not rebuilt


async def test_no_key_never_builds_a_client(monkeypatch):
    import tavily

    def boom(*a, **kw):
        raise AssertionError("TavilyClient must not be created without a key")

    monkeypatch.setattr(tavily, "TavilyClient", boom)
    s = TavilySearch("")
    assert (await s.search("q", 1)).status is SourceStatus.SEARCH_FAILED


def test_module_has_no_client_at_import():
    assert not hasattr(search, "client")
