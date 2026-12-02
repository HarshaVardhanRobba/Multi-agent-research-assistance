# Orchestration: the LangGraph state machine, per-step commits, locking, resume and recovery.

from __future__ import annotations

import asyncio
import logging
import time
import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, TypedDict

from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph

from agents import Planner, Researcher, Supervisor, Writer
from budget import BudgetService
from config import Settings
from extract import PageExtractor
from graphrag_client import make_graphrag
from llm import LLM, fetch_usage, make_llm
from models import DecisionType, RunState, RunStatus, SQStatus, TraceStep
from report import fallback_report
from search import TavilySearch
from store import Store

log = logging.getLogger(__name__)

RECURSION_LIMIT = 100
RUN_ID_PATTERN = r"^run_[0-9a-f]{12}$"


def new_run_id() -> str:
    return f"run_{secrets.token_hex(6)}"


class GraphState(TypedDict):
    run: RunState


class LockLost(Exception):
    """Another worker took the run over. Stop quietly; that worker carries on."""


class PlannerFailed(Exception):
    pass


@dataclass
class Services:
    settings: Settings
    store: Store
    budgets: BudgetService
    planner: Planner
    researcher: Researcher
    supervisor: Supervisor
    writer: Writer
    usage_fetcher: Callable[[str], Awaitable[Optional[dict]]] = fetch_usage


def build_services(
    settings: Settings,
    store: Optional[Store] = None,
    llm_factory: Callable[..., Any] = make_llm,
    search: Optional[TavilySearch] = None,
    extractor: Optional[PageExtractor] = None,
    graphrag: Any = "default",
    usage_fetcher: Callable[[str], Awaitable[Optional[dict]]] = fetch_usage,
    sleep: Optional[Callable[[float], Any]] = None,
) -> Services:
    """The shared pieces. Every argument can be replaced, which is how tests avoid real services.

    All model calls go through the LLM gateway via llm_factory (make_llm by default).
    """
    store = store or Store.from_url(settings.redis_url, settings.run_ttl_seconds)
    budgets = BudgetService(settings)
    llm = LLM(settings, budgets, factory=llm_factory, **({"sleep": sleep} if sleep else {}))
    researcher = Researcher(
        settings,
        budgets,
        llm,
        search or TavilySearch(settings.tavily_api_key),
        extractor or PageExtractor(settings),
        store,
        make_graphrag(settings) if graphrag == "default" else graphrag,
    )
    return Services(
        settings=settings,
        store=store,
        budgets=budgets,
        planner=Planner(llm, settings),
        researcher=researcher,
        supervisor=Supervisor(llm, settings, budgets),
        writer=Writer(llm, settings, budgets),
        usage_fetcher=usage_fetcher,
    )


# ── Small helpers on the run ─────────────────────────────────────────────

SELECT_ORDER = (SQStatus.IN_PROGRESS, SQStatus.NEEDS_REVISION, SQStatus.PENDING)


def pick_sub_questions(run: RunState, limit: int) -> list[str]:
    """Up to `limit` open sub-questions: IN_PROGRESS first (a crash left them mid-way), then NEEDS_REVISION,
    then PENDING, each group in plan order."""
    if run.plan is None:
        return []
    picked: list[str] = []
    for wanted in SELECT_ORDER:
        for sq in run.plan.sub_questions:
            if len(picked) < limit and run.sq_status.get(sq.id, SQStatus.PENDING) is wanted:
                picked.append(sq.id)
    return picked


def pick_sub_question(run: RunState) -> Optional[str]:
    picked = pick_sub_questions(run, 1)
    return picked[0] if picked else None


def batch_key(prefix: str, batch: dict[str, int]) -> str:
    """e.g. research:SQ-1:1+SQ-2:1. The same batch always gets the same key."""
    return f"{prefix}:" + "+".join(f"{sq_id}:{p}" for sq_id, p in batch.items())


def research_key(run: RunState) -> str:
    return batch_key("research", run.current_batch)


def supervise_key(run: RunState) -> str:
    return batch_key("supervise", run.current_batch)


def step_key(node: str, run: RunState) -> str:
    """A name for this exact step, the same on every retry, used for done_keys and snapshots."""
    if node == "planner":
        return "plan"
    if node == "select":
        return f"select:{len(run.decisions)}"
    if node == "researcher":
        return research_key(run)
    if node == "supervisor":
        return supervise_key(run)
    return "write"


def _sq(run: RunState, sq_id: str):
    return next(sq for sq in run.plan.sub_questions if sq.id == sq_id)


# ── Routing: plain functions over the state ──────────────────────────────


def route_start(state: GraphState) -> str:
    run = state["run"]
    if run.finished:
        return END
    if run.plan is None:
        return "planner"
    return "select"


def route_after_planner(state: GraphState) -> str:
    return END if state["run"].finished else "select"


def route_after_select(state: GraphState) -> str:
    run = state["run"]
    if run.finished:
        return END
    if not run.current_batch:
        return "writer"
    if research_key(run) in run.done_keys:
        return "supervisor"  # this round already ran before a crash: do not search again
    return "researcher"


def route_after_researcher(state: GraphState) -> str:
    return END if state["run"].finished else "supervisor"


def route_after_supervisor(state: GraphState) -> str:
    return END if state["run"].finished else "select"


def route_after_writer(state: GraphState) -> str:
    return END


# ── The orchestrator ─────────────────────────────────────────────────────


NodeFn = Callable[[RunState], Awaitable[tuple[RunState, dict[str, Any]]]]


class Orchestrator:
    def __init__(self, services: Services):
        self.s = services
        self.store = services.store
        self.budgets = services.budgets
        self._tokens: dict[str, str] = {}  # run_id -> lock token held by this process
        self._tasks: set[asyncio.Task] = set()
        self.graph = self._compile()

    # -- graph -----------------------------------------------------------

    def _compile(self):
        g = StateGraph(GraphState)
        g.add_node("planner", self._wrap("planner", "planner", self.planner_node))
        g.add_node("select", self._wrap("select", None, self.select_node))
        g.add_node("researcher", self._wrap("researcher", "researcher", self.researcher_node))
        g.add_node("supervisor", self._wrap("supervisor", "supervisor", self.supervisor_node))
        g.add_node("writer", self._wrap("writer", "writer", self.writer_node))
        g.add_conditional_edges(START, route_start, ["planner", "select", END])
        g.add_conditional_edges("planner", route_after_planner, ["select", END])
        g.add_conditional_edges("select", route_after_select, ["researcher", "supervisor", "writer", END])
        g.add_conditional_edges("researcher", route_after_researcher, ["supervisor", END])
        g.add_conditional_edges("supervisor", route_after_supervisor, ["select", END])
        g.add_conditional_edges("writer", route_after_writer, [END])
        return g.compile()

    def _wrap(self, node: str, agent: Optional[str], fn: NodeFn):
        """Every node goes through here: lock check, snapshot reuse, clock, trace, atomic commit, event."""

        async def wrapped(state: GraphState) -> GraphState:
            run = state["run"]
            await self._check_lock(run.run_id)
            key = step_key(node, run)

            if key in run.done_keys:
                return {"run": run}
            snap = await self.store.snapshot(run.run_id, key)
            if snap is not None:  # the step finished before a crash: reuse its result, do not redo work
                return {"run": snap}

            self.budgets.tick(run.budget)
            before = self.budgets.snapshot(run.budget)
            started = time.perf_counter()
            try:
                run, info = await fn(run)
                error = None
            except LockLost:
                raise
            except Exception as exc:
                log.exception("node %s failed for run %s", node, run.run_id)
                info, error = {}, f"{type(exc).__name__}: {exc}"[:500]
            self.budgets.tick(run.budget)
            after = self.budgets.snapshot(run.budget)

            run.trace.append(
                TraceStep(
                    step=len(run.trace) + 1,
                    node=node,
                    agent=agent,
                    input=info.get("input", {}),
                    output=info.get("output", {}),
                    tool_calls=info.get("tool_calls", []),
                    input_tokens=after[0] - before[0],
                    output_tokens=after[1] - before[1],
                    cost_usd=after[2] - before[2],
                    latency_ms=(time.perf_counter() - started) * 1000,
                    error=error,
                )
            )
            if error:
                await self._fail(run, error)
                return {"run": run}

            if agent is not None:  # after every agent step, read the run's real cost from the gateway
                await self._check_gateway_cost(run, node)

            run.done_keys.append(key)
            await self._check_lock(run.run_id)
            await self.store.commit(run, snapshot_key=key)
            await self.store.emit(run.run_id, f"{node}_done", {"stage": run.stage, "status": run.status.value, **info.get("event", {})})
            if run.status in (RunStatus.COMPLETED, RunStatus.COMPLETED_PARTIAL, RunStatus.BUDGET_EXCEEDED):
                await self.store.emit(run.run_id, "report_completed", {
                    "status": run.status.value, "cost_usd": run.budget.gateway_cost_usd,
                    "calls": run.budget.gateway_calls,
                })
            return {"run": run}

        return wrapped

    async def _check_gateway_cost(self, run: RunState, node: str) -> None:
        """GET {GATEWAY_URL}/usage/{run_id}. At or past MAX_RUN_COST_USD, research stops like any other budget."""
        try:
            usage = await self.s.usage_fetcher(run.run_id)
        except Exception as exc:  # the cost check must never break a run; the token caps still apply
            log.warning("could not read gateway usage for run %s: %s", run.run_id, exc)
            return
        if not usage:
            return
        b = run.budget
        b.gateway_cost_usd = float(usage.get("cost_usd", 0.0))
        b.gateway_calls = int(usage.get("calls", 0))
        b.gateway_failovers = int(usage.get("failovers", 0))
        if b.gateway_cost_usd >= b.max_run_cost_usd:
            if not b.exceeded_reason:
                b.exceeded_reason = (
                    f"gateway cost ceiling reached (${b.gateway_cost_usd:.4f} >= ${b.max_run_cost_usd:.2f})"
                )
            if node == "writer":  # the report is already written; the run still ends as over budget
                run.status = RunStatus.BUDGET_EXCEEDED

    @staticmethod
    def cost_ceiling_hit(run: RunState) -> bool:
        return run.budget.gateway_cost_usd >= run.budget.max_run_cost_usd

    async def _fail(self, run: RunState, error: str) -> None:
        run.status = RunStatus.FAILED
        run.error = error
        run.stage = "failed"
        await self.store.commit(run)
        await self.store.emit(run.run_id, "run_failed", {"error": error})

    # -- nodes -----------------------------------------------------------

    async def planner_node(self, run: RunState) -> tuple[RunState, dict]:
        run.status = RunStatus.PLANNING
        plan, result = await self.s.planner.plan(run.run_id, run.question, run.budget)
        if plan is None:  # nothing can be researched without a plan, so this step failing fails the run
            raise PlannerFailed(f"planner returned no valid plan ({result.status}): {result.error}")
        run.plan = plan
        run.sq_status = {sq.id: SQStatus.PENDING for sq in plan.sub_questions}
        run.status = RunStatus.RESEARCHING
        run.stage = "planned"
        return run, {
            "input": {"question": run.question},
            "output": {"sub_questions": [sq.question for sq in plan.sub_questions]},
            "event": {"sub_questions": len(plan.sub_questions)},
        }

    async def select_node(self, run: RunState) -> tuple[RunState, dict]:
        ok, reason = self.budgets.allow_research(run.budget)
        if not ok:
            self._stop_remaining(run)
            run.current_batch = {}
            run.stage = "research_stopped"
            return run, {"output": {"stopped": reason}, "event": {"stopped": reason}}

        picked = pick_sub_questions(run, self.s.settings.max_parallel_research)
        run.current_batch = {sq_id: run.budget.revisions_by_sub_question.get(sq_id, 0) + 1 for sq_id in picked}
        if not picked:
            run.stage = "research_done"
            return run, {"output": {"selected": []}}
        for sq_id in picked:
            run.sq_status[sq_id] = SQStatus.IN_PROGRESS
        label = ", ".join(f"{k} pass {v}" for k, v in run.current_batch.items())
        run.stage = f"selected {label}"
        return run, {"output": {"selected": run.current_batch}, "event": {"sub_questions": run.current_batch}}

    def _stop_remaining(self, run: RunState) -> None:
        """Budget is gone: close every open sub-question with an honest status."""
        for sq_id, status in run.sq_status.items():
            if status is SQStatus.PENDING:
                run.sq_status[sq_id] = SQStatus.BUDGET_STOPPED
            elif status in (SQStatus.IN_PROGRESS, SQStatus.NEEDS_REVISION):
                has = any(f.sub_question_id == sq_id for f in run.findings)
                run.sq_status[sq_id] = SQStatus.COMPLETED if has else SQStatus.BUDGET_STOPPED

    async def _research_one(self, run: RunState, sq_id: str, pass_no: int):
        sq = _sq(run, sq_id)
        refined = None
        if pass_no > 1:
            last = next((d for d in reversed(run.decisions) if d.sub_question_id == sq.id), None)
            refined = last.refined_queries if last else []
        out = await self.s.researcher.research(run, sq, pass_no, refined)
        return sq, pass_no, refined, out

    async def researcher_node(self, run: RunState) -> tuple[RunState, dict]:
        """Research every sub-question in the batch at the same time.

        They share one budget object, so caps hold across all of them. Each researcher numbers its findings
        from the same starting point, so ids are reassigned here, in batch order, to keep F-001.. unique.
        """
        results = await asyncio.gather(
            *(self._research_one(run, sq_id, pass_no) for sq_id, pass_no in run.current_batch.items())
        )
        per_sq, tool_calls, inputs = [], [], []
        for sq, pass_no, refined, out in results:
            for finding in out.findings:
                finding.finding_id = f"F-{len(run.findings) + 1:03d}"
                run.findings.append(finding)
            run.sources.extend(out.sources)
            tool_calls += [{"sub_question": sq.id, **call} for call in out.tool_calls]
            inputs.append({"sub_question": sq.id, "pass": pass_no, "queries": refined or sq.search_queries})
            per_sq.append({
                "sub_question": sq.id,
                "pass": pass_no,
                "findings": len(out.findings),
                "sources": len(out.sources),
                "dropped_claims": out.dropped_claims,
                "searches": out.searches_run,
                "halted": out.stop_reason is not None,
                "stop_reason": out.stop_reason,
            })
        run.stage = "researched " + ", ".join(f"{k} pass {v}" for k, v in run.current_batch.items())
        summary = {
            "findings": sum(s["findings"] for s in per_sq),
            "sources": sum(s["sources"] for s in per_sq),
            "dropped_claims": sum(s["dropped_claims"] for s in per_sq),
            "searches": sum(s["searches"] for s in per_sq),
            "halted": any(s["halted"] for s in per_sq),
            "stop_reason": next((s["stop_reason"] for s in per_sq if s["stop_reason"]), None),
            "per_sub_question": per_sq,
        }
        return run, {
            "input": {"batch": inputs},
            "output": summary,
            "tool_calls": tool_calls,
            "event": {"sub_questions": list(run.current_batch), "findings": summary["findings"]},
        }

    async def supervisor_node(self, run: RunState) -> tuple[RunState, dict]:
        """Review every sub-question in the batch at the same time, then apply the decisions in batch order."""
        subs = [_sq(run, sq_id) for sq_id in run.current_batch]
        results = await asyncio.gather(*(self.s.supervisor.decide(run, sq) for sq in subs))
        outputs = []
        for sq, (decision, _) in zip(subs, results):
            run.decisions.append(decision)
            if decision.decision is DecisionType.APPROVE:
                run.sq_status[sq.id] = SQStatus.COMPLETED
            elif decision.decision is DecisionType.SKIP:
                run.sq_status[sq.id] = SQStatus.INSUFFICIENT
            else:
                run.sq_status[sq.id] = SQStatus.NEEDS_REVISION
                run.budget.revisions_by_sub_question[sq.id] = run.budget.revisions_by_sub_question.get(sq.id, 0) + 1
            outputs.append({"sub_question": sq.id, "decision": decision.decision.value,
                            "deterministic": decision.deterministic, "refined_queries": decision.refined_queries,
                            "reasoning": decision.reasoning})
        batch = dict(run.current_batch)
        run.current_batch = {}
        run.stage = "reviewed " + ", ".join(f"{o['sub_question']}: {o['decision']}" for o in outputs)
        return run, {
            "input": {"batch": batch},
            "output": {"decisions": outputs},
            "event": {"decisions": {o["sub_question"]: o["decision"] for o in outputs}},
        }

    async def writer_node(self, run: RunState) -> tuple[RunState, dict]:
        run.status = RunStatus.WRITING
        if self.cost_ceiling_hit(run):
            # Over the dollar ceiling: no more model calls. Deliver the findings as a code-built report.
            report, problem = fallback_report(run, "the run reached its MAX_RUN_COST_USD ceiling"), "cost ceiling"
            run.report = report
            run.status = RunStatus.BUDGET_EXCEEDED
            run.stage = "written"
            return run, {
                "input": {"findings": len(run.findings)},
                "output": {"fallback": True, "cited": len(report.cited_ids), "problem": problem},
                "event": {"fallback": True, "cited": len(report.cited_ids)},
            }
        report, _, problem = await self.s.writer.write(run)
        if report is None:
            report = fallback_report(run, problem or "the writer did not produce a report")
        run.report = report
        stopped = any(s is SQStatus.BUDGET_STOPPED for s in run.sq_status.values())
        partial = report.fallback or bool(run.budget.exceeded_reason) or stopped
        run.status = RunStatus.COMPLETED_PARTIAL if partial else RunStatus.COMPLETED
        run.stage = "written"
        return run, {
            "input": {"findings": len(run.findings)},
            "output": {"fallback": report.fallback, "cited": len(report.cited_ids), "problem": problem},
            "event": {"fallback": report.fallback, "cited": len(report.cited_ids)},
        }

    # -- locking ---------------------------------------------------------

    async def _check_lock(self, run_id: str) -> None:
        token = self._tokens.get(run_id)
        if token is None or not await self.store.refresh_lock(run_id, token, self.s.settings.lock_ttl_seconds):
            raise LockLost(run_id)

    async def _heartbeat(self, run_id: str, token: str) -> None:
        interval = max(1.0, self.s.settings.lock_ttl_seconds / 3)
        while True:
            await asyncio.sleep(interval)
            if not await self.store.refresh_lock(run_id, token, self.s.settings.lock_ttl_seconds):
                log.warning("lost lock for run %s", run_id)
                return

    # -- entry points ----------------------------------------------------

    async def create_run(self, question: str, overrides: Optional[dict] = None) -> RunState:
        run = RunState(run_id=new_run_id(), question=question, budget=self.budgets.new_budget(overrides))
        await self.store.commit(run)
        await self.store.emit(run.run_id, "run_queued", {"question": question})
        return run

    async def execute(self, run_id: str) -> bool:
        """Run (or resume) one run to the end. False if another worker holds it or it is already finished."""
        token = Store.new_lock_token()
        if not await self.store.acquire_lock(run_id, token, self.s.settings.lock_ttl_seconds):
            return False
        self._tokens[run_id] = token
        heartbeat = asyncio.create_task(self._heartbeat(run_id, token))
        try:
            run = await self.store.load(run_id)
            if run is None or run.finished:
                return False
            self.budgets.resume_clock(run.budget)  # downtime since the last tick is not charged
            run.attempts += 1
            await self.store.commit(run)
            await self.store.emit(run_id, "run_started" if run.attempts == 1 else "run_resumed",
                                  {"attempt": run.attempts})
            try:
                await self.graph.ainvoke({"run": run}, config={"recursion_limit": RECURSION_LIMIT})
            except LockLost:
                log.warning("run %s handed to another worker", run_id)
            except GraphRecursionError:
                latest = await self.store.load(run_id) or run
                await self._fail(latest, f"graph exceeded {RECURSION_LIMIT} steps")
            except Exception as exc:  # anything the node wrapper did not catch
                log.exception("run %s crashed", run_id)
                latest = await self.store.load(run_id) or run
                if not latest.finished:
                    await self._fail(latest, f"{type(exc).__name__}: {exc}"[:500])
            return True
        finally:
            heartbeat.cancel()
            self._tokens.pop(run_id, None)
            await self.store.release_lock(run_id, token)

    def schedule(self, run_id: str) -> asyncio.Task:
        task = asyncio.create_task(self.execute(run_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def recover(self) -> list[str]:
        """Schedule every unfinished run that no live worker holds. Returns the ids scheduled."""
        running = {t.get_name() for t in self._tasks}
        scheduled = []
        for run_id in await self.store.list_active():
            if f"exec:{run_id}" in running:
                continue
            if await self.store.r.exists(f"lock:run:{run_id}"):
                continue  # a live worker holds it (its heartbeat keeps the lock alive)
            task = self.schedule(run_id)
            task.set_name(f"exec:{run_id}")
            scheduled.append(run_id)
        return scheduled

    async def sweep_forever(self, interval: Optional[float] = None) -> None:
        interval = interval or self.s.settings.sweep_interval_seconds
        while True:
            try:
                await self.recover()
            except Exception:
                log.exception("recovery sweep failed")
            await asyncio.sleep(interval)
