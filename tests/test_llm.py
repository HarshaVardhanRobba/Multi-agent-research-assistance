"""Gateway routing in src/llm.py and the graph: headers and request class per agent, the dollar ceiling,
and 503/400 handling. The gateway is faked with respx; requests go through the real ChatOpenAI and httpx hooks."""

import asyncio
import logging
import uuid

import httpx
import pytest
from pydantic import BaseModel

import llm as llm_module
from agents import ROLES
from budget import BudgetService
from fakes import (
    GATEWAY_KEY,
    GATEWAY_URL,
    SLEEPS,
    FakeGateway,
    gateway_error,
    make_orchestrator,
    make_settings,
    tool_response,
)
from llm import LLM, PROVIDER_LOG, fetch_usage, make_llm
from models import RunStatus

QUESTION = "How does Redis persist data to disk?"
EXPECTED_ROUTES = {  # function name -> (X-Feature, request class)
    "Plan": ("planner", "smart"),
    "ClaimsOut": ("researcher", "fast"),
    "DecisionOut": ("supervisor", "fast"),
    "ReportDraft": ("writer", "smart"),
}


class Answer(BaseModel):
    """A city."""

    city: str
    population: int


@pytest.fixture
def gateway_env(monkeypatch):
    monkeypatch.setenv("GATEWAY_URL", GATEWAY_URL)
    monkeypatch.setenv("GATEWAY_KEY", GATEWAY_KEY)


def make_llm_service(gateway: FakeGateway):
    settings = make_settings()
    budgets = BudgetService(settings)
    gateway.start()

    async def no_sleep(seconds):
        SLEEPS.append(seconds)

    return LLM(settings, budgets, sleep=no_sleep), budgets


async def call(service, **kw):
    args = dict(feature="planner", run_id="run_0123456789ab", request_class="smart", max_tokens=100)
    args.update(kw)
    return await service.structured("sys", "user", Answer, **args)


# ── make_llm itself ──────────────────────────────────────────────────────


def test_make_llm_configuration(gateway_env):
    chat = make_llm("planner", "run_0123456789ab", "fast", max_tokens=50)
    assert chat.model_name == "fast"  # a request class, never a real model name
    assert chat.openai_api_base == GATEWAY_URL
    assert chat.openai_api_key.get_secret_value() == GATEWAY_KEY
    assert chat.max_retries == 0  # the gateway owns retries and failover
    assert chat.request_timeout == 120
    assert chat.default_headers == {"X-Feature": "planner", "X-Run-Id": "run_0123456789ab"}
    assert isinstance(chat.http_client, httpx.Client)
    assert isinstance(chat.http_async_client, httpx.AsyncClient)
    assert chat.http_client.event_hooks["request"]  # sets X-Request-Id
    assert asyncio.iscoroutinefunction(make_llm("w", "r").http_async_client.event_hooks["request"][0])


def test_make_llm_requires_gateway_url(monkeypatch):
    monkeypatch.delenv("GATEWAY_URL", raising=False)
    with pytest.raises(RuntimeError, match="GATEWAY_URL"):
        make_llm("planner", "run_x")


def test_sync_client_sends_headers_and_fresh_request_ids(gateway_env):
    gw = FakeGateway(sync=True).start()
    chat = make_llm("planner", "run_0123456789ab", "smart").with_structured_output(
        Answer, method="function_calling")
    gw.script["Answer"] = [tool_response({"city": "Oslo", "population": 1})] * 2
    assert chat.invoke("x") == Answer(city="Oslo", population=1)  # sync path: http_client
    chat.invoke("x")
    first, second = gw.requests
    for req in gw.requests:
        assert req.headers["Authorization"] == f"Bearer {GATEWAY_KEY}"
        assert req.headers["X-Feature"] == "planner"
        assert req.headers["X-Run-Id"] == "run_0123456789ab"
        uuid.UUID(req.headers["X-Request-Id"])
    assert first.headers["X-Request-Id"] != second.headers["X-Request-Id"]
    assert gw.bodies[0]["model"] == "smart"


async def test_async_client_uses_function_calling(gateway_env):
    gw = FakeGateway({"Answer": [tool_response({"city": "Rome", "population": 3})]})
    service, budgets = make_llm_service(gw)
    b = budgets.new_budget()
    res = await call(service, budget=b)
    assert res.ok and res.status == "ok" and res.parsed == Answer(city="Rome", population=3)
    body = gw.bodies[0]
    assert body["tool_choice"]["function"]["name"] == "Answer"  # forced function call
    assert body["tools"][0]["function"]["name"] == "Answer"
    assert "response_format" not in body  # no json_mode / provider-specific options
    uuid.UUID(gw.requests[0].headers["X-Request-Id"])
    assert res.providers == ["groq"]
    assert res.cost_usd == pytest.approx(0.0001)
    assert (b.input_tokens, b.output_tokens) == (100, 50)
    assert b.cost_usd == pytest.approx(0.0001)  # the gateway's reported cost, charged to the run


async def test_invalid_output_gets_one_repair_with_the_error(gateway_env):
    gw = FakeGateway({"Answer": [tool_response(raw='{"city": "Paris"}'), tool_response({"city": "Paris", "population": 2})]})
    service, budgets = make_llm_service(gw)
    b = budgets.new_budget()
    res = await call(service, budget=b)
    assert res.ok and res.attempts == 2
    assert "rejected" in gw.bodies[1]["messages"][-1]["content"]
    assert b.total_tokens == 300  # both attempts charged


async def test_two_invalid_outputs_return_structured_failure(gateway_env):
    gw = FakeGateway({"Answer": [tool_response(raw='{"x": 1}'), tool_response(raw='{"y": 2}')]})
    service, budgets = make_llm_service(gw)
    b = budgets.new_budget()
    res = await call(service, budget=b)
    assert res.parsed is None and res.status == "invalid_output"
    assert res.error.startswith("output invalid after retry")
    assert b.total_tokens == 300


# ── 503 and 400 ──────────────────────────────────────────────────────────


async def test_503_retried_once_after_retry_after(gateway_env):
    gw = FakeGateway({"Answer": [gateway_error(503, "7"), tool_response({"city": "Lima", "population": 9})]})
    service, _ = make_llm_service(gw)
    res = await call(service)
    assert res.ok and res.status == "ok"
    assert SLEEPS == [7.0]  # waited Retry-After before the single retry
    assert len(gw.calls) == 2


async def test_503_twice_becomes_structured_status(gateway_env):
    gw = FakeGateway({"Answer": [gateway_error(503), gateway_error(503)]})
    service, _ = make_llm_service(gw)
    res = await call(service)  # does not raise
    assert res.parsed is None
    assert res.status == "gateway_unavailable"
    assert res.retry_after == 10.0
    assert "503" in res.error
    assert len(gw.calls) == 2  # one retry only


async def test_retry_after_is_capped(gateway_env):
    gw = FakeGateway({"Answer": [gateway_error(503, "3600"), tool_response({"city": "Quito", "population": 1})]})
    service, _ = make_llm_service(gw)
    await call(service)
    assert SLEEPS == [llm_module.MAX_RETRY_AFTER_SECONDS]


async def test_400_is_logged_with_request_id(gateway_env, caplog):
    gw = FakeGateway({"Answer": [gateway_error(400)]})
    service, _ = make_llm_service(gw)
    with caplog.at_level(logging.ERROR, logger="llm"):
        res = await call(service)
    rid = gw.requests[0].headers["X-Request-Id"]
    assert res.status == "bad_request" and rid in res.error
    assert any(rid in r.getMessage() and "400" in r.getMessage() for r in caplog.records)
    assert len(gw.calls) == 1  # a bug is not retried


async def test_provider_header_is_logged_by_response_hook(gateway_env):
    PROVIDER_LOG.clear()
    gw = FakeGateway({"Answer": [tool_response({"city": "Bern", "population": 1})]}, provider="gemini")
    service, _ = make_llm_service(gw)
    await call(service, feature="writer", run_id="run_aaaaaaaaaaaa")
    entry = PROVIDER_LOG[-1]
    assert entry["provider"] == "gemini" and entry["feature"] == "writer" and entry["run_id"] == "run_aaaaaaaaaaaa"


async def test_fetch_usage(gateway_env):
    gw = FakeGateway({"Answer": [tool_response({"city": "Kyiv", "population": 1})]})
    service, _ = make_llm_service(gw)
    assert await fetch_usage("run_bbbbbbbbbbbb") is None  # 404: nothing recorded yet
    await call(service, run_id="run_bbbbbbbbbbbb")
    usage = await fetch_usage("run_bbbbbbbbbbbb")
    assert usage["cost_usd"] == pytest.approx(0.0001) and usage["calls"] == 1
    req = gw.usage_requests[-1]
    assert req.headers["Authorization"] == f"Bearer {GATEWAY_KEY}" and req.headers["X-Feature"]
    uuid.UUID(req.headers["X-Request-Id"])


# ── Per-agent routing through the whole graph ────────────────────────────


async def test_each_agent_sends_its_feature_class_and_run_id(monkeypatch):
    orch, gw, _ = make_orchestrator(monkeypatch)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    assert set(gw.calls) == set(EXPECTED_ROUTES)
    ids = set()
    for name, req, body in zip(gw.calls, gw.requests, gw.bodies):
        feature, request_class = EXPECTED_ROUTES[name]
        assert req.headers["X-Feature"] == feature, name
        assert body["model"] == request_class, name
        assert req.headers["X-Run-Id"] == run.run_id
        assert req.headers["Authorization"] == f"Bearer {GATEWAY_KEY}"
        ids.add(req.headers["X-Request-Id"])
    assert len(ids) == len(gw.requests)  # a fresh X-Request-Id on every call
    assert {f: c for f, c in ROLES.values()} == {"planner": "smart", "researcher": "fast",
                                                  "supervisor": "fast", "writer": "smart"}


# ── Dollar ceiling (MAX_RUN_COST_USD) ────────────────────────────────────


async def test_cost_ceiling_stops_run_as_budget_exceeded(monkeypatch):
    # The gateway reports this run past its ceiling as soon as the planner has spent anything.
    gw = FakeGateway(usage=lambda run_id, t: {"cost_usd": 0.75, "calls": t.get("calls", 0), "failovers": 1})
    orch, _, tavily = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    done = await orch.store.load(run.run_id)
    assert done.status is RunStatus.BUDGET_EXCEEDED
    assert done.finished
    assert "gateway cost ceiling" in done.budget.exceeded_reason
    assert done.budget.gateway_cost_usd == 0.75 and done.budget.gateway_failovers == 1
    assert gw.calls == ["Plan"]  # no research or writer calls after the ceiling
    assert tavily.queries == []
    assert done.report and done.report.fallback  # stopped gracefully, findings delivered without a model
    events = [e["type"] for e in await orch.store.history(run.run_id)]
    assert events[-1] == "report_completed"
    assert (await orch.store.history(run.run_id))[-1]["data"]["status"] == "budget_exceeded"


async def test_cost_checked_after_every_agent_step(monkeypatch):
    orch, gw, _ = make_orchestrator(monkeypatch)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    done = await orch.store.load(run.run_id)
    agent_steps = [t for t in done.trace if t.node in ("planner", "researcher", "supervisor", "writer")]
    assert len(gw.usage_requests) == len(agent_steps)
    assert done.status is RunStatus.COMPLETED
    assert done.budget.gateway_cost_usd == pytest.approx(len(gw.calls) * 0.0001)  # in the final metadata
    assert done.budget.gateway_calls == len(gw.calls)


async def test_ceiling_reached_by_the_writer_marks_run(monkeypatch):
    def usage(run_id, totals):
        cost = 1.0 if "ReportDraft" in gw.calls else 0.01
        return {"cost_usd": cost, "calls": totals.get("calls", 0)}

    gw = FakeGateway(usage=usage)
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    done = await orch.store.load(run.run_id)
    assert done.status is RunStatus.BUDGET_EXCEEDED
    assert done.report and not done.report.fallback  # the writer's report was kept


async def test_lower_ceiling_per_request(monkeypatch):
    gw = FakeGateway(usage=lambda run_id, t: {"cost_usd": 0.02, "calls": 1})
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION, {"max_run_cost_usd": 0.01})
    await orch.execute(run.run_id)
    assert (await orch.store.load(run.run_id)).status is RunStatus.BUDGET_EXCEEDED


async def test_usage_endpoint_failure_does_not_break_the_run(monkeypatch):
    gw = FakeGateway(usage=lambda run_id, t: (_ for _ in ()).throw(httpx.ConnectError("down")))
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    assert (await orch.store.load(run.run_id)).status is RunStatus.COMPLETED


# ── 503 inside the graph: a status the run acts on, never a crash ────────


async def test_supervisor_503_becomes_code_decision(monkeypatch):
    gw = FakeGateway({"DecisionOut": lambda body, n: gateway_error(503)})
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    done = await orch.store.load(run.run_id)
    assert done.status is RunStatus.COMPLETED  # the run carried on
    assert all(d.deterministic and "gateway_unavailable" in d.reasoning for d in done.decisions)
    assert gw.calls.count("DecisionOut") == 2 * len(done.decisions)  # one retry per call, then the step fails


async def test_researcher_503_skips_the_page_and_continues(monkeypatch):
    gw = FakeGateway({"ClaimsOut": lambda body, n: gateway_error(503)})
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    done = await orch.store.load(run.run_id)
    assert done.findings == []
    calls = [c for t in done.trace for c in t.tool_calls if c.get("tool") == "extract"]
    assert calls and all(c["status"] == "gateway_unavailable" for c in calls)
    assert done.status is RunStatus.COMPLETED_PARTIAL and done.report.fallback


async def test_planner_503_fails_the_run_cleanly(monkeypatch):
    gw = FakeGateway({"Plan": lambda body, n: gateway_error(503)})
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)  # does not raise
    done = await orch.store.load(run.run_id)
    assert done.status is RunStatus.FAILED and "gateway_unavailable" in done.error
    assert (await orch.store.history(run.run_id))[-1]["type"] == "run_failed"


async def test_writer_503_falls_back(monkeypatch):
    gw = FakeGateway({"ReportDraft": lambda body, n: gateway_error(503)})
    orch, _, _ = make_orchestrator(monkeypatch, llm=gw)
    run = await orch.create_run(QUESTION)
    await orch.execute(run.run_id)
    done = await orch.store.load(run.run_id)
    assert done.status is RunStatus.COMPLETED_PARTIAL and done.report.fallback
