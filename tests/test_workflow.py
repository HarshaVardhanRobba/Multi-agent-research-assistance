"""The whole graph in src/graph.py with fake model, search and pages on fakeredis."""

import asyncio
import time

import fakeredis.aioredis
import httpx
import pytest

from fakes import Crash, FakeOpenAI, FakeTavily, make_orchestrator, tool_response
from models import DecisionType, RunStatus, SQStatus, SourceStatus

QUESTION = "How does Redis persist data to disk?"


async def run_once(orch, overrides=None):
    run = await orch.create_run(QUESTION, overrides)
    await orch.execute(run.run_id)
    return await orch.store.load(run.run_id)


async def test_full_run_produces_cited_report(monkeypatch):
    orch, llm, tavily = make_orchestrator(monkeypatch)
    run = await run_once(orch)
    assert run.status is RunStatus.COMPLETED
    assert set(run.sq_status.values()) == {SQStatus.COMPLETED}
    assert [f.finding_id for f in run.findings] == [f"F-{i:03d}" for i in range(1, len(run.findings) + 1)]
    assert run.report and not run.report.fallback
    assert run.report.cited_ids == ["F-001"]
    assert run.report.stripped_ids == ["F-999"]  # invented id removed
    assert "F-999]" not in run.report.markdown and ", F-999" not in run.report.markdown  # only named in the notes
    nodes = [t.node for t in run.trace]
    assert nodes[0] == "planner" and nodes[-1] == "writer"
    assert {"researcher", "supervisor", "select"} <= set(nodes)
    assert sum(t.input_tokens + t.output_tokens for t in run.trace) == run.budget.total_tokens
    events = [e["type"] for e in await orch.store.history(run.run_id)]
    assert events[0] == "run_queued" and events[-1] == "report_completed"
    assert await orch.store.list_active() == []


async def test_invented_quotes_are_dropped(monkeypatch):
    orch, _, _ = make_orchestrator(monkeypatch)
    run = await run_once(orch)
    assert all("moon" not in f.snippet for f in run.findings)
    research = [t for t in run.trace if t.node == "researcher"]
    assert sum(t.output["dropped_claims"] for t in research) >= 1


async def test_only_one_revision(monkeypatch):
    always_revise = lambda kwargs, n: tool_response(  # noqa: E731
        {"decision": "revise", "reasoning": "more", "refined_queries": [f"refined query {n}"]})
    orch, llm, _ = make_orchestrator(monkeypatch, llm=FakeOpenAI({"DecisionOut": always_revise}))
    run = await run_once(orch)
    for sq_id in run.sq_status:
        decisions = [d for d in run.decisions if d.sub_question_id == sq_id]
        assert [d.decision for d in decisions] == [DecisionType.REVISE, DecisionType.APPROVE]
        assert decisions[-1].deterministic is True  # the limit is enforced by code, not by the model
        assert run.budget.revisions_by_sub_question[sq_id] == 1
    assert run.budget.searches_by_sub_question["SQ-1"] <= run.budget.max_searches_per_sub_question


async def test_revise_without_queries_becomes_code_decision(monkeypatch):
    llm = FakeOpenAI({"DecisionOut": lambda kw, n: tool_response({"decision": "revise", "reasoning": "x"})})
    orch, _, _ = make_orchestrator(monkeypatch, llm=llm)
    run = await run_once(orch)
    assert all(d.deterministic for d in run.decisions)
    assert all(d.decision is not DecisionType.REVISE for d in run.decisions)


async def test_crash_mid_research_resumes_without_redoing_work(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    llm = FakeOpenAI(crash=("DecisionOut", 1))  # dies in the first supervisor step
    orch, _, tavily = make_orchestrator(monkeypatch, redis=redis, llm=llm)
    run = await orch.create_run(QUESTION)
    with pytest.raises(Crash):
        await orch.execute(run.run_id)
    mid = await orch.store.load(run.run_id)
    assert mid.status is RunStatus.RESEARCHING
    assert "plan" in mid.done_keys and "research:SQ-1:1+SQ-2:1" in mid.done_keys  # both researched together
    searches_before = len(tavily.queries)
    plans_before = llm.calls.count("Plan")

    await redis.delete(f"lock:run:{run.run_id}")  # a real crash leaves the lock to expire
    orch2, _, _ = make_orchestrator(monkeypatch, redis=redis, llm=llm, tavily=tavily)
    assert await orch2.recover() == [run.run_id]
    await asyncio.gather(*orch2._tasks)

    done = await orch2.store.load(run.run_id)
    assert done.status is RunStatus.COMPLETED
    assert done.attempts == 2
    assert llm.calls.count("Plan") == plans_before  # the plan was not redone
    assert [t.node for t in done.trace].count("planner") == 1
    assert done.done_keys.count("research:SQ-1:1+SQ-2:1") == 1
    assert tavily.queries[searches_before:] == []  # research finished before the crash: nothing searched again


async def test_downtime_is_not_charged(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    llm = FakeOpenAI(crash=("DecisionOut", 1))
    orch, _, tavily = make_orchestrator(monkeypatch, redis=redis, llm=llm)
    run = await orch.create_run(QUESTION)
    with pytest.raises(Crash):
        await orch.execute(run.run_id)
    mid = await orch.store.load(run.run_id)
    mid.budget.last_tick_epoch = time.time() - 3 * 3600  # pretend the process was down for three hours
    await orch.store.commit(mid)
    await redis.delete(f"lock:run:{run.run_id}")
    orch2, _, _ = make_orchestrator(monkeypatch, redis=redis, llm=llm, tavily=tavily)
    await orch2.execute(run.run_id)
    done = await orch2.store.load(run.run_id)
    assert done.status is RunStatus.COMPLETED
    assert done.budget.active_seconds < 60


async def test_one_worker_per_run(monkeypatch):
    orch, _, _ = make_orchestrator(monkeypatch)
    run = await orch.create_run(QUESTION)
    await orch.store.acquire_lock(run.run_id, "someone-else", 30)
    assert await orch.execute(run.run_id) is False
    assert await orch.recover() == []
    assert (await orch.store.load(run.run_id)).status is RunStatus.QUEUED


async def test_concurrent_execute_runs_once(monkeypatch):
    orch, llm, _ = make_orchestrator(monkeypatch)
    run = await orch.create_run(QUESTION)
    results = await asyncio.gather(orch.execute(run.run_id), orch.execute(run.run_id))
    assert sorted(results) == [False, True]
    assert llm.calls.count("Plan") == 1


async def test_tiny_budget_ends_partial_and_writer_still_runs(monkeypatch):
    orch, llm, _ = make_orchestrator(monkeypatch)
    run = await run_once(orch, {"max_total_tokens": 1000})
    assert run.status is RunStatus.COMPLETED_PARTIAL
    assert run.budget.exceeded_reason
    assert run.budget.total_tokens <= 1000
    assert run.report is not None
    assert any("stopped early" in item for item in run.report.limitations)


async def test_writer_uses_reserve_after_research_ceiling(monkeypatch):
    # Research ceiling = 75% of 5000 = 3750 tokens. Each fake call is 150 tokens.
    orch, llm, _ = make_orchestrator(monkeypatch)
    run = await run_once(orch, {"max_total_tokens": 5000})
    assert "ReportDraft" in llm.calls  # the writer was called, not starved
    assert run.budget.total_tokens <= 5000


async def test_planner_failure_marks_failed(monkeypatch):
    llm = FakeOpenAI({"Plan": lambda kw, n: tool_response(None, raw='{"nope": 1}')})
    orch, _, _ = make_orchestrator(monkeypatch, llm=llm)
    run = await run_once(orch)
    assert run.status is RunStatus.FAILED and "planner" in run.error
    assert (await orch.store.history(run.run_id))[-1]["type"] == "run_failed"
    assert await orch.store.list_active() == []


async def test_search_failure_is_a_status_not_a_crash(monkeypatch):
    orch, _, _ = make_orchestrator(monkeypatch, tavily=FakeTavily(fail=RuntimeError("401 Unauthorized")))
    run = await run_once(orch)
    assert run.status is RunStatus.COMPLETED_PARTIAL
    assert run.findings == []
    assert {s.status for s in run.sources} == {SourceStatus.SEARCH_FAILED}
    assert run.report.fallback and "No usable evidence" in run.report.markdown


async def test_paywalled_pages_recorded(monkeypatch):
    orch, _, _ = make_orchestrator(monkeypatch, page_handler=lambda r: httpx.Response(402))
    run = await run_once(orch)
    assert run.findings == []
    assert any(s.status is SourceStatus.PAYWALLED for s in run.sources)
    assert run.status is RunStatus.COMPLETED_PARTIAL


async def test_writer_failure_falls_back(monkeypatch):
    llm = FakeOpenAI({"ReportDraft": lambda kw, n: tool_response(None, raw="{bad")})
    orch, _, _ = make_orchestrator(monkeypatch, llm=llm)
    run = await run_once(orch)
    assert run.status is RunStatus.COMPLETED_PARTIAL
    assert run.report.fallback and run.report.cited_ids


async def test_finished_run_is_not_rerun(monkeypatch):
    orch, llm, _ = make_orchestrator(monkeypatch)
    run = await run_once(orch)
    calls = len(llm.calls)
    assert await orch.execute(run.run_id) is False
    assert len(llm.calls) == calls


async def test_sub_questions_are_researched_in_parallel(monkeypatch):
    orch, llm, _ = make_orchestrator(monkeypatch)
    run = await run_once(orch)
    first_research = next(t for t in run.trace if t.node == "researcher")
    assert {b["sub_question"] for b in first_research.input["batch"]} == {"SQ-1", "SQ-2"}
    assert len([t for t in run.trace if t.node == "researcher"]) == 1  # one round covered both
    ids = [f.finding_id for f in run.findings]
    assert ids == [f"F-{i:03d}" for i in range(1, len(ids) + 1)]  # unique across the parallel researchers
    assert {f.sub_question_id for f in run.findings} == {"SQ-1", "SQ-2"}


async def test_parallel_research_overlaps_in_time(monkeypatch):
    import asyncio as aio

    from fakes import CLAIMS

    async def slow_claims(kwargs, n):  # every extraction takes 0.3 s
        await aio.sleep(0.3)
        return tool_response(CLAIMS)

    class SlowOpenAI(FakeOpenAI):
        async def create(self, **kwargs):
            if kwargs["tool_choice"]["function"]["name"] == "ClaimsOut":
                self.calls.append("ClaimsOut")
                return await slow_claims(kwargs, 0)
            return await super().create(**kwargs)

    timings = {}
    for parallel in (1, 2):
        orch, llm, _ = make_orchestrator(monkeypatch, llm=SlowOpenAI(), max_parallel_research=parallel)
        start = time.perf_counter()
        run = await run_once(orch)
        timings[parallel] = time.perf_counter() - start
        assert run.status is RunStatus.COMPLETED
    assert timings[2] < timings[1] * 0.8


async def test_parallel_one_keeps_sequential_order(monkeypatch):
    orch, _, _ = make_orchestrator(monkeypatch, max_parallel_research=1)
    run = await run_once(orch)
    batches = [[b["sub_question"] for b in t.input["batch"]] for t in run.trace if t.node == "researcher"]
    assert batches == [["SQ-1"], ["SQ-2"]]


async def test_shared_budget_caps_hold_in_parallel(monkeypatch):
    orch, _, _ = make_orchestrator(monkeypatch)
    run = await run_once(orch, {"max_total_searches": 2})
    assert run.budget.searches_used <= 2
