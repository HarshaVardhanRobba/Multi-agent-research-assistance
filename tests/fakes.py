"""A fake LLM gateway (served through respx), fake Tavily and fake web pages. Nothing here touches the network.

The fake gateway speaks the real contract: OpenAI-style chat completions at {GATEWAY_URL}/chat/completions with
X-Gateway-Provider and X-Gateway-Cost-USD headers, and GET {GATEWAY_URL}/usage/{run_id} totals per X-Run-Id.
Requests go through the real make_llm -> ChatOpenAI -> httpx path, hooks included.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

import fakeredis.aioredis
import httpx
import respx

import extract
from config import Settings
from extract import PageExtractor
from graph import Orchestrator, build_services
from search import TavilySearch
from store import Store

TOKEN = "test-token-0123456789abcdef"
GATEWAY_URL = "http://gateway.test/v1"
GATEWAY_KEY = "gw-research-assistant-key"
COST_PER_CALL = 0.0001

QUOTE_AOF = "Redis AOF persistence logs every write operation received by the server."
QUOTE_RDB = "RDB persistence performs point-in-time snapshots of your dataset at specified intervals."
ARTICLE = (
    "<html><head><title>Redis Persistence</title></head><body><article><p>"
    + f"{QUOTE_AOF} {QUOTE_RDB} " * 6
    + "</p></article></body></html>"
)


@dataclass
class Reply:
    """One scripted model reply: a function call with these arguments."""

    args: Any = None
    raw: Optional[str] = None
    tokens_in: int = 100
    tokens_out: int = 50


def tool_response(obj: Any = None, tokens_in: int = 100, tokens_out: int = 50, raw: Optional[str] = None) -> Reply:
    return Reply(args=obj, raw=raw, tokens_in=tokens_in, tokens_out=tokens_out)


def gateway_error(status: int, retry_after: str = "10") -> httpx.Response:
    code = {503: "all_providers_degraded", 400: "bad_request"}.get(status, "error")
    return httpx.Response(status, json={"error": {"message": f"fake {status}", "type": "x", "code": code}},
                          headers={"Retry-After": retry_after} if status == 503 else {})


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
DEFAULTS = {"Plan": PLAN, "ClaimsOut": CLAIMS, "DecisionOut": {"decision": "approve", "reasoning": "covered"},
            "ReportDraft": DRAFT}


class Crash(BaseException):
    """Simulates the process dying: not an Exception, so no handler in the app catches it."""


def crash_once(obj: Any, method: str) -> None:
    """Make obj.method raise Crash the first time it is called (the process "dies" in that step).

    The crash is raised outside LangChain on purpose: LangChain catches even BaseException from the transport.
    """
    real = getattr(obj, method)
    state = {"done": False}

    async def wrapper(*args, **kwargs):
        if not state["done"]:
            state["done"] = True
            raise Crash(f"simulated crash in {method}")
        return await real(*args, **kwargs)

    setattr(obj, method, wrapper)


class FakeGateway:
    """Answers by function name. `script` maps a name to a list of replies (used in order) or to a
    callable(body, n) returning one. A reply is a Reply, an httpx.Response (e.g. gateway_error(503)) or
    an exception to raise. Missing names fall back to sensible defaults."""

    def __init__(
        self,
        script: Optional[dict[str, Any]] = None,
        delays: Optional[dict[str, float]] = None,
        usage: Optional[Callable[[str, dict], Optional[dict]]] = None,
        provider: str = "groq",
        sync: bool = False,  # True for tests that use the synchronous http_client
    ):
        self.script = script or {}
        self.delays = delays or {}
        self.usage_override = usage
        self.provider = provider
        self.calls: list[str] = []
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []
        self.usage_requests: list[httpx.Request] = []
        self.totals: dict[str, dict] = {}
        self.router = respx.mock(base_url=GATEWAY_URL, assert_all_called=False, assert_all_mocked=True)
        self.router.post("/chat/completions").mock(side_effect=self._chat_core if sync else self._chat)
        self.router.get(path__regex=r"/usage/(?P<run_id>[^/]+)$").mock(side_effect=self._usage)

    # -- respx side effects ---------------------------------------------

    async def _chat(self, request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["tool_choice"]["function"]["name"]
        if self.delays.get(name):
            await asyncio.sleep(self.delays[name])
        return self._chat_core(request)

    def _chat_core(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body["tool_choice"]["function"]["name"]
        self.calls.append(name)
        self.requests.append(request)
        self.bodies.append(body)
        n = self.calls.count(name)
        item = self.script.get(name)
        if callable(item):
            item = item(body, n)
        elif isinstance(item, list):
            item = item.pop(0) if item else None
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, httpx.Response):
            return item
        reply = item if isinstance(item, Reply) else Reply(args=DEFAULTS[name])
        return self._completion(request, body, name, reply)

    def _completion(self, request: httpx.Request, body: dict, name: str, reply: Reply) -> httpx.Response:
        run_id = request.headers.get("X-Run-Id")
        if run_id:
            t = self.totals.setdefault(run_id, {"cost_usd": 0.0, "calls": 0})
            t["cost_usd"] += COST_PER_CALL
            t["calls"] += 1
        args = reply.raw if reply.raw is not None else json.dumps(reply.args)
        payload = {
            "id": "chatcmpl-fake", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{
                "index": 0, "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": name, "arguments": args}}]},
            }],
            "usage": {"prompt_tokens": reply.tokens_in, "completion_tokens": reply.tokens_out,
                      "total_tokens": reply.tokens_in + reply.tokens_out},
        }
        return httpx.Response(200, json=payload, headers={
            "X-Gateway-Provider": self.provider, "X-Gateway-Model": f"{self.provider}-{body['model']}",
            "X-Gateway-Cost-USD": f"{COST_PER_CALL:.6f}", "X-Request-Id": request.headers.get("X-Request-Id", ""),
        })

    def _usage(self, request: httpx.Request, run_id: str) -> httpx.Response:
        self.usage_requests.append(request)
        totals = self.totals.get(run_id)
        data = self.usage_override(run_id, totals or {}) if self.usage_override else (
            {"run_id": run_id, "tenant": "research-assistant", "cost_usd": totals["cost_usd"],
             "calls": totals["calls"], "interactive_calls": totals["calls"], "job_calls": 0, "failovers": 0}
            if totals else None
        )
        if data is None:
            return httpx.Response(404, json={"error": {"message": "no usage", "code": "run_not_found"}})
        return httpx.Response(200, json=data)

    # -- lifecycle --------------------------------------------------------

    def start(self) -> "FakeGateway":
        for other in list(ACTIVE):
            if other is not self:
                other.stop()
        if self not in ACTIVE:
            self.router.start()
            ACTIVE.append(self)
        return self

    def stop(self) -> None:
        if self in ACTIVE:
            self.router.stop()
            ACTIVE.remove(self)


ACTIVE: list[FakeGateway] = []
FakeOpenAI = FakeGateway  # older tests use this name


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


async def _no_sleep(seconds: float) -> None:
    SLEEPS.append(seconds)


SLEEPS: list[float] = []


def make_settings(**kw) -> Settings:
    data = dict(
        gateway_url=GATEWAY_URL,
        gateway_key=GATEWAY_KEY,
        tavily_api_key="tvly-test",
        api_auth_token=TOKEN,
        lock_ttl_seconds=5,
        sweep_interval_seconds=1,
        rate_limit_per_minute=1000,
    )
    data.update(kw)
    return Settings(**data)


def make_orchestrator(
    monkeypatch,
    redis=None,
    llm: Optional[FakeGateway] = None,
    tavily: Optional[FakeTavily] = None,
    page_handler: Optional[Callable] = None,
    **settings_kw,
) -> tuple[Orchestrator, FakeGateway, FakeTavily]:
    monkeypatch.setattr(extract, "is_public_url", _always_public)  # fake hostnames have no DNS
    monkeypatch.setenv("GATEWAY_URL", GATEWAY_URL)  # make_llm reads these, exactly as in production
    monkeypatch.setenv("GATEWAY_KEY", GATEWAY_KEY)
    settings = make_settings(**settings_kw)
    gateway = (llm or FakeGateway()).start()
    tavily = tavily or FakeTavily()
    handler = page_handler or (lambda request: httpx.Response(200, html=ARTICLE))
    extractor = PageExtractor(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store = Store(redis or fakeredis.aioredis.FakeRedis(decode_responses=True), settings.run_ttl_seconds)
    services = build_services(
        settings, store, search=TavilySearch("k", client=tavily), extractor=extractor, graphrag=None, sleep=_no_sleep
    )
    return Orchestrator(services), gateway, tavily
