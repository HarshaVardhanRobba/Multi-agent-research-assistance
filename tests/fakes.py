"""Fake OpenAI, Tavily and web server shared by the workflow and API tests. Nothing here touches the network."""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace as NS
from typing import Any, Callable, Optional

import fakeredis.aioredis
import httpx

import extract
from config import Settings
from extract import PageExtractor
from graph import Orchestrator, build_services
from search import TavilySearch
from store import Store

TOKEN = "test-token-0123456789abcdef"
QUOTE_AOF = "Redis AOF persistence logs every write operation received by the server."
QUOTE_RDB = "RDB persistence performs point-in-time snapshots of your dataset at specified intervals."
ARTICLE = (
    "<html><head><title>Redis Persistence</title></head><body><article><p>"
    + f"{QUOTE_AOF} {QUOTE_RDB} " * 6
    + "</p></article></body></html>"
)


def tool_response(obj: Any, tokens_in: int = 100, tokens_out: int = 50, raw: Optional[str] = None):
    call = NS(function=NS(arguments=raw if raw is not None else json.dumps(obj)))
    return NS(
        choices=[NS(message=NS(tool_calls=[call], content=None), finish_reason="tool_calls")],
        usage=NS(prompt_tokens=tokens_in, completion_tokens=tokens_out),
    )


PLAN = {
    "objective_summary": "Explain Redis persistence.",
    "sub_questions": [
        {"question": "How does Redis AOF persistence work?", "rationale": "r",
         "search_queries": ["redis aof", "aof fsync policy"], "expected_evidence": "docs"},
        {"question": "How does Redis RDB persistence work?", "rationale": "r",
         "search_queries": ["redis rdb snapshot"], "expected_evidence": "docs"},
    ],
}
CLAIMS = {"claims": [
    {"claim": "AOF logs every write.", "quote": QUOTE_AOF},
    {"claim": "Invented claim.", "quote": "Redis was first released on the moon by a team of cats."},
]}
DRAFT = {
    "title": "Redis persistence",
    "summary": "Redis can log every write operation to an append-only file [F-001].",
    "sections": [{"heading": "AOF", "body": "AOF persistence logs every write operation received [F-001, F-999]."}],
    "limitations": ["Only web sources were used."],
}


class FakeOpenAI:
    """Answers by function name. `script` maps a name to a list of responses or exceptions (used in order),
    or to a callable(kwargs, n) returning one. Missing names fall back to sensible defaults."""

    def __init__(self, script: Optional[dict[str, Any]] = None, crash: Optional[tuple[str, int]] = None):
        self.script = script or {}
        self.calls: list[str] = []
        self.requests: list[dict] = []
        self.crash = crash  # (function name, call number) -> raise Crash once
        self.chat = NS(completions=self)

    async def create(self, **kwargs):
        name = kwargs["tool_choice"]["function"]["name"]
        self.calls.append(name)
        self.requests.append(kwargs)
        n = self.calls.count(name)
        if self.crash and self.crash == (name, n):
            self.crash = None
            raise Crash(f"simulated crash in {name}")
        item = self.script.get(name)
        if callable(item):
            item = item(kwargs, n)
        elif isinstance(item, list):
            item = item.pop(0) if item else None
        if isinstance(item, BaseException):
            raise item
        if item is not None:
            return item
        return tool_response(self.default(name, n))

    def default(self, name: str, n: int) -> dict:
        if name == "Plan":
            return PLAN
        if name == "ClaimsOut":
            return CLAIMS
        if name == "DecisionOut":
            return {"decision": "approve", "reasoning": "covered"}
        if name == "ReportDraft":
            return DRAFT
        raise AssertionError(f"unexpected function {name}")


class Crash(BaseException):
    """Simulates the process dying: not an Exception, so no handler in the app catches it."""


class FakeTavily:
    def __init__(self, fail: Optional[Exception] = None):
        self.fail = fail
        self.queries: list[str] = []
        self.counter = itertools.count()

    def search(self, query: str, **kwargs):
        self.queries.append(query)
        if self.fail:
            raise self.fail
        i = next(self.counter)
        return {"results": [{"url": f"https://site{i}.example/page", "title": f"Page {i}", "content": "x"}]}


async def _always_public(url: str) -> bool:
    return True


def make_settings(**kw) -> Settings:
    data = dict(
        openai_api_key="sk-test",
        tavily_api_key="tvly-test",
        api_auth_token=TOKEN,
        planner_model="m",
        writer_model="m",
        extract_model="m",
        supervisor_model="m",
        model_prices={"m": (1.0, 2.0)},
        lock_ttl_seconds=5,
        sweep_interval_seconds=1,
        rate_limit_per_minute=1000,
    )
    data.update(kw)
    return Settings(**data)


def make_orchestrator(
    monkeypatch,
    redis=None,
    llm: Optional[FakeOpenAI] = None,
    tavily: Optional[FakeTavily] = None,
    page_handler: Optional[Callable] = None,
    **settings_kw,
) -> tuple[Orchestrator, FakeOpenAI, FakeTavily]:
    monkeypatch.setattr(extract, "is_public_url", _always_public)  # fake hostnames have no DNS
    settings = make_settings(**settings_kw)
    llm = llm or FakeOpenAI()
    tavily = tavily or FakeTavily()
    handler = page_handler or (lambda request: httpx.Response(200, html=ARTICLE))
    extractor = PageExtractor(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store = Store(redis or fakeredis.aioredis.FakeRedis(decode_responses=True), settings.run_ttl_seconds)
    services = build_services(
        settings, store, llm_client=llm, search=TavilySearch("k", client=tavily), extractor=extractor, graphrag=None
    )
    return Orchestrator(services), llm, tavily
