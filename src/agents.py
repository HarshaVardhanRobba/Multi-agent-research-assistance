# The four agents. Models suggest; code enforces caps, budgets, ids and evidence checks.

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel, Field

from budget import BudgetService
from config import Settings
from extract import Page, PageExtractor
from llm import LLM, LLMResult
from models import (
    BudgetState,
    Decision,
    DecisionOut,
    DecisionType,
    Finding,
    Plan,
    Report,
    ReportDraft,
    RunState,
    SourceRecord,
    SourceStatus,
    SubQuestion,
)
from report import build_report
from search import Hit, SearchResult, TavilySearch
from sources import SourcePolicy, canonicalize_url, domain_of, passage_in_text
from store import Store

# Which gateway request class and X-Feature each agent uses. The gateway maps classes to real models.
ROLES: dict[str, tuple[str, str]] = {  # agent -> (feature, request class)
    "planner": ("planner", "smart"),
    "researcher": ("researcher", "fast"),  # summarising pages and extracting findings
    "supervisor": ("supervisor", "fast"),  # checking output against the plan
    "writer": ("writer", "smart"),
}


def role(agent: str) -> dict[str, str]:
    feature, request_class = ROLES[agent]
    return {"feature": feature, "request_class": request_class}


# Output token limits per role.
PLANNER_MAX_TOKENS = 1500
EXTRACT_MAX_TOKENS = 1200
SUPERVISOR_MAX_TOKENS = 600
WRITER_MAX_TOKENS = 3000

MIN_QUOTE_CHARS = 20  # shorter "quotes" match almost any page, so they prove nothing
CHARS_PER_TOKEN = 4  # rough size estimate for budget checks


def estimate(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN + 1


def _norm_query(q: str) -> str:
    return re.sub(r"\s+", " ", q).strip().lower()


# ── Planner ──────────────────────────────────────────────────────────────

PLANNER_SYSTEM = """You plan web research. Break the user's question into focused sub-questions.

Rules:
- Each sub-question covers a different aspect; no two overlap.
- Each must be answerable from public web pages.
- Give 1 to 3 search queries per sub-question: short, specific, the words a page would actually contain.
- Queries must differ from each other; do not repeat the question verbatim.
- Prefer fewer, sharper sub-questions over many vague ones.
- Say what evidence would answer each one (data, official docs, studies, dates)."""


class Planner:
    def __init__(self, llm: LLM, settings: Settings):
        self.llm = llm
        self.settings = settings

    async def plan(self, run_id: str, question: str, budget: BudgetState) -> tuple[Optional[Plan], LLMResult]:
        cap = budget.max_sub_questions
        user = f"Question: {question}\n\nReturn at most {cap} sub-questions."
        result = await self.llm.structured(
            PLANNER_SYSTEM, user, Plan, run_id=run_id, max_tokens=PLANNER_MAX_TOKENS, budget=budget,
            **role("planner"),
        )
        if result.parsed is None:
            return None, result
        return self.enforce(result.parsed, cap, question), result

    create = plan  # the build guide calls this Planner.create

    @staticmethod
    def enforce(plan: Plan, cap: int, question: str) -> Plan:
        """Cap the count in code, number the ids SQ-1.., and drop repeated queries across the whole plan."""
        seen: set[str] = set()
        subs: list[SubQuestion] = []
        for i, sq in enumerate(plan.sub_questions[: max(cap, 1)], start=1):
            queries: list[str] = []
            for q in sq.search_queries:
                key = _norm_query(q)
                if key and key not in seen:
                    seen.add(key)
                    queries.append(q.strip())
            if not queries:  # every query was a repeat: fall back to the sub-question itself
                queries = [sq.question.strip()]
                seen.add(_norm_query(sq.question))
            subs.append(sq.model_copy(update={"id": f"SQ-{i}", "search_queries": queries[:3]}))
        return plan.model_copy(update={"sub_questions": subs})


# ── Researcher ───────────────────────────────────────────────────────────

EXTRACT_SYSTEM = """You extract evidence from one web page for one research sub-question.

Rules:
- Return at most {max_claims} claims that help answer the sub-question. Return none if the page does not help.
- Each claim is one short factual sentence in your own words.
- Each quote is copied EXACTLY from the page text, character for character, 1 to 3 sentences long.
  It must support the claim on its own. Never paraphrase, join or shorten a quote.
- Use only the page text. No outside knowledge."""


class ClaimOut(BaseModel):
    claim: str = Field(description="One short factual sentence answering part of the sub-question.")
    quote: str = Field(description="Exact text copied from the page that supports the claim.")


class ClaimsOut(BaseModel):
    """Claims extracted from one page, each with an exact supporting quote."""

    claims: list[ClaimOut] = Field(default_factory=list)


GraphRAGLookup = Callable[[str], Awaitable[Optional[dict]]]
"""Optional second source: question -> {"claim", "snippet", "url", "title"} or None."""


@dataclass
class ResearchOutcome:
    findings: list[Finding] = field(default_factory=list)
    sources: list[SourceRecord] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    dropped_claims: int = 0  # claims whose quote was not on the page
    searches_run: int = 0
    stop_reason: Optional[str] = None  # set when a budget halted this pass
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class Researcher:
    def __init__(
        self,
        settings: Settings,
        budget: BudgetService,
        llm: LLM,
        search: TavilySearch,
        extractor: PageExtractor,
        store: Optional[Store] = None,
        graphrag: Optional[GraphRAGLookup] = None,
    ):
        self.settings = settings
        self.budget = budget
        self.llm = llm
        self.search = search
        self.extractor = extractor
        self.store = store
        self.graphrag = graphrag
        self.policy = SourcePolicy(settings.max_results_per_domain)

    # -- caching ---------------------------------------------------------

    async def _cached(self, run_id: str, key: str) -> Any:
        return await self.store.cache_get(run_id, key) if self.store else None

    async def _cache(self, run_id: str, key: str, value: Any) -> None:
        if self.store:
            await self.store.cache_put(run_id, key, value)

    async def _search(self, run: RunState, sq_id: str, query: str) -> tuple[SearchResult, bool]:
        key = f"search:{self.settings.results_per_search}:{_norm_query(query)}"
        cached = await self._cached(run.run_id, key)
        if cached is not None:
            hits = [Hit(**h) for h in cached["hits"]]
            return SearchResult(cached["query"], SourceStatus(cached["status"]), hits, cached["detail"]), True
        result = await self.search.search(query, self.settings.results_per_search)
        self.budget.record_search(run.budget, sq_id)
        if result.status in (SourceStatus.SUCCESS, SourceStatus.NO_RESULTS):  # do not cache passing failures
            data = asdict(result)
            data["status"] = result.status.value
            await self._cache(run.run_id, key, data)
        return result, False

    async def _fetch(self, run: RunState, canonical: str, url: str) -> tuple[Page, bool]:
        key = f"page:{canonical}"
        cached = await self._cached(run.run_id, key)
        if cached is not None:
            cached["status"] = SourceStatus(cached["status"])
            return Page(**cached), True
        page = await self.extractor.fetch(url)
        if page.status is SourceStatus.SUCCESS:
            data = asdict(page)
            data["status"] = page.status.value
            await self._cache(run.run_id, key, data)
        return page, False

    # -- main loop -------------------------------------------------------

    def choose_queries(self, sq: SubQuestion, pass_no: int, refined: Optional[list[str]]) -> list[str]:
        return list(sq.search_queries) if pass_no == 1 else list(refined or [])

    def _search_allowance(self, b: BudgetState, sq_id: str, pass_no: int) -> int:
        """Searches this pass may run. Pass 1 holds one back for a possible revision."""
        cap = b.max_searches_per_sub_question
        if pass_no == 1 and b.max_revision_attempts > 0 and cap > 1:
            cap -= 1
        return max(0, cap - b.searches_by_sub_question.get(sq_id, 0))

    async def research(
        self, run: RunState, sq: SubQuestion, pass_no: int = 1, refined_queries: Optional[list[str]] = None
    ) -> ResearchOutcome:
        out = ResearchOutcome()
        b = run.budget
        allowance = self._search_allowance(b, sq.id, pass_no)

        for query in self.choose_queries(sq, pass_no, refined_queries):
            if allowance <= 0:
                break
            ok, reason = self.budget.allow_search(b, sq.id)
            if not ok:
                if b.exceeded_reason:
                    out.stop_reason = b.exceeded_reason
                break
            result, cached = await self._search(run, sq.id, query)
            if not cached:
                allowance -= 1
                out.searches_run += 1
            out.tool_calls.append(
                {"tool": "search", "query": query, "status": result.status.value, "hits": len(result.hits), "cached": cached}
            )
            if result.status is not SourceStatus.SUCCESS:
                out.sources.append(
                    SourceRecord(
                        canonical_url=f"search:{query}",
                        domain="",
                        title=query,
                        status=result.status,
                        detail=result.detail or None,
                        sub_question_id=sq.id,
                    )
                )
                continue

            allowed: list[tuple[Hit, str, str]] = []
            for hit in result.hits:
                decision = self.policy.evaluate(hit.url, run.sources + out.sources)
                if not decision.allowed:
                    out.sources.append(
                        SourceRecord(
                            canonical_url=decision.canonical_url,
                            domain=decision.domain,
                            title=hit.title,
                            status=decision.status,
                            sub_question_id=sq.id,
                        )
                    )
                    continue
                # Reserve the slot now so later hits in this batch see it for duplicate and domain checks.
                out.sources.append(
                    SourceRecord(
                        canonical_url=decision.canonical_url,
                        domain=decision.domain,
                        title=hit.title,
                        status=SourceStatus.SUCCESS,
                        detail="pending",
                        sub_question_id=sq.id,
                    )
                )
                allowed.append((hit, decision.canonical_url, decision.domain))

            if not allowed:
                continue
            ok, reason = self.budget.allow_research(b)
            if not ok:
                out.stop_reason = reason
                out.sources = [s for s in out.sources if s.detail != "pending"]
                break

            pages = await asyncio.gather(*(self._fetch(run, canon, hit.url) for hit, canon, _ in allowed))
            for (hit, canon, domain), (page, cached) in zip(allowed, pages):
                record = SourceRecord(
                    canonical_url=canon,
                    domain=domain,
                    title=page.title or hit.title,
                    status=page.status,
                    detail=page.detail or None,
                    http_status=page.http_status,
                    chars=page.chars,
                    sub_question_id=sq.id,
                )
                out.sources = [s for s in out.sources if not (s.canonical_url == canon and s.detail == "pending")]
                out.sources.append(record)
                out.tool_calls.append(
                    {"tool": "fetch", "url": canon, "status": page.status.value, "chars": page.chars, "cached": cached}
                )

            for (hit, canon, _), (page, _) in zip(allowed, pages):
                if page.status is not SourceStatus.SUCCESS or out.stop_reason:
                    continue
                stop = await self._extract(run, sq, page, canon, hit, out)
                if stop:
                    out.stop_reason = stop
            if out.stop_reason:
                break

        if pass_no == 1 and self.graphrag is not None and not out.stop_reason:
            await self._graphrag(run, sq, out)
        return out

    async def _extract(
        self, run: RunState, sq: SubQuestion, page: Page, canon: str, hit: Hit, out: ResearchOutcome
    ) -> Optional[str]:
        """Pull claims from one page. Returns a stop reason if the budget refuses the call."""
        max_claims = self.settings.max_claims_per_page
        system = EXTRACT_SYSTEM.format(max_claims=max_claims)
        user = f"Sub-question: {sq.question}\nExpected evidence: {sq.expected_evidence}\n\nPage title: {page.title}\nPage text:\n{page.text}"
        ok, reason = self.budget.allow_call(run.budget, estimate(system + user) + EXTRACT_MAX_TOKENS)
        if not ok:
            return reason

        # Provider failover happens inside the gateway, so there is no fallback model here.
        result = await self.llm.structured(
            system, user, ClaimsOut, run_id=run.run_id, max_tokens=EXTRACT_MAX_TOKENS, budget=run.budget,
            **role("researcher"),
        )
        self._add_usage(out, result)

        claims = result.parsed.claims[:max_claims] if result.parsed else []
        kept = 0
        for c in claims:
            quote = c.quote.strip()
            if len(quote) < MIN_QUOTE_CHARS or not passage_in_text(quote, page.text):
                out.dropped_claims += 1
                continue
            out.findings.append(
                Finding(
                    finding_id=self._next_id(run, out),
                    sub_question_id=sq.id,
                    claim=c.claim.strip(),
                    snippet=quote,
                    source_url=canon,
                    source_title=page.title or hit.title,
                    origin="web",
                )
            )
            kept += 1
        out.tool_calls.append(
            {"tool": "extract", "url": canon, "class": result.request_class, "status": result.status,
             "providers": result.providers, "claims": len(claims), "kept": kept, "error": result.error}
        )
        return None

    async def _graphrag(self, run: RunState, sq: SubQuestion, out: ResearchOutcome) -> None:
        try:
            item = await self.graphrag(sq.question)
        except Exception as exc:  # optional source: never fail the pass
            out.tool_calls.append({"tool": "graphrag", "error": f"{type(exc).__name__}: {exc}"[:200]})
            return
        if not item or not item.get("claim") or not item.get("snippet") or not item.get("url"):
            out.tool_calls.append({"tool": "graphrag", "found": False})
            return
        out.findings.append(
            Finding(
                finding_id=self._next_id(run, out),
                sub_question_id=sq.id,
                claim=item["claim"],
                snippet=item["snippet"],
                source_url=canonicalize_url(item["url"]),
                source_title=item.get("title", "") or domain_of(item["url"]),
                origin="graphrag",
            )
        )
        out.tool_calls.append({"tool": "graphrag", "found": True})

    @staticmethod
    def _next_id(run: RunState, out: ResearchOutcome) -> str:
        """F-001.. numbered across the whole run, not per sub-question."""
        return f"F-{len(run.findings) + len(out.findings) + 1:03d}"

    @staticmethod
    def _add_usage(out: ResearchOutcome, result: LLMResult) -> None:
        out.input_tokens += result.input_tokens
        out.output_tokens += result.output_tokens
        out.cost_usd += result.cost_usd


# ── Supervisor ───────────────────────────────────────────────────────────

SUPERVISOR_SYSTEM = """You review the evidence gathered for one research sub-question and decide what happens next.

- approve: the findings answer the sub-question well enough.
- revise: something specific is missing and one more search pass could find it.
  Give 1 or 2 new search queries that target exactly the gap. Do not repeat earlier queries.
- skip: the evidence is not there and more searching is unlikely to help.

Judge only the findings shown. Be brief."""


class Supervisor:
    def __init__(self, llm: LLM, settings: Settings, budget: BudgetService):
        self.llm = llm
        self.settings = settings
        self.budget = budget

    @staticmethod
    def _code(sq_id: str, has_findings: bool, why: str) -> Decision:
        return Decision(
            sub_question_id=sq_id,
            decision=DecisionType.APPROVE if has_findings else DecisionType.SKIP,
            reasoning=why,
            deterministic=True,
        )

    def code_decision(self, run: RunState, sq: SubQuestion) -> Optional[Decision]:
        """Decide without the model when another pass is impossible anyway."""
        b = run.budget
        has = any(f.sub_question_id == sq.id for f in run.findings)
        if b.revisions_by_sub_question.get(sq.id, 0) >= b.max_revision_attempts:
            return self._code(sq.id, has, "revision limit reached")
        if b.searches_by_sub_question.get(sq.id, 0) >= b.max_searches_per_sub_question:
            return self._code(sq.id, has, "searches for this sub-question used up")
        if b.searches_used >= b.max_total_searches:
            return self._code(sq.id, has, "total search budget used up")
        ok, reason = self.budget.allow_research(b)
        if not ok:
            return self._code(sq.id, has, f"budget exhausted: {reason}")
        return None

    @staticmethod
    def digest(run: RunState, sq: SubQuestion) -> str:
        findings = [f for f in run.findings if f.sub_question_id == sq.id]
        sources = [s for s in run.sources if s.sub_question_id == sq.id]
        lines = [f"Sub-question: {sq.question}", f"Expected evidence: {sq.expected_evidence}",
                 f"Queries already used: {'; '.join(sq.search_queries)}", "", f"Findings ({len(findings)}):"]
        lines += [f'- [{f.finding_id}] {f.claim} (quote: "{f.snippet[:300]}") — {f.source_title or f.source_url}'
                  for f in findings] or ["- none"]
        counts: dict[str, int] = {}
        for s in sources:
            counts[s.status.value] = counts.get(s.status.value, 0) + 1
        lines += ["", "Source outcomes: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none")]
        return "\n".join(lines)

    async def decide(self, run: RunState, sq: SubQuestion) -> tuple[Decision, Optional[LLMResult]]:
        decided = self.code_decision(run, sq)
        if decided is not None:
            return decided, None
        has = any(f.sub_question_id == sq.id for f in run.findings)
        user = self.digest(run, sq)
        ok, reason = self.budget.allow_call(run.budget, estimate(SUPERVISOR_SYSTEM + user) + SUPERVISOR_MAX_TOKENS)
        if not ok:
            return self._code(sq.id, has, f"budget exhausted: {reason}"), None

        result = await self.llm.structured(
            SUPERVISOR_SYSTEM, user, DecisionOut, run_id=run.run_id, max_tokens=SUPERVISOR_MAX_TOKENS,
            budget=run.budget, **role("supervisor"),
        )
        if result.parsed is None:  # invalid output, or the gateway was still down after one retry
            return self._code(sq.id, has, f"supervisor model failed ({result.status}): {result.error}"), result
        out = result.parsed
        used = {_norm_query(q) for q in sq.search_queries}
        queries = [q.strip() for q in out.refined_queries if q.strip() and _norm_query(q) not in used][:2]
        if out.decision is DecisionType.REVISE and not queries:
            return self._code(sq.id, has, "model asked to revise but gave no new queries"), result
        return (
            Decision(sub_question_id=sq.id, decision=out.decision, reasoning=out.reasoning,
                     refined_queries=queries if out.decision is DecisionType.REVISE else []),
            result,
        )


# ── Writer ───────────────────────────────────────────────────────────────

WRITER_SYSTEM = """You write a research report using ONLY the numbered findings provided.

Rules:
- Every factual sentence ends with citations to the findings it uses, like [F-001] or [F-001, F-003].
- Cite only ids from the registry. Never invent ids.
- Use no outside knowledge. If the findings do not cover something, say so in limitations.
- Where findings disagree, say so and cite both sides.
- Organise sections around the sub-questions. Be concise and specific."""


class Writer:
    def __init__(self, llm: LLM, settings: Settings, budget: BudgetService):
        self.llm = llm
        self.settings = settings
        self.budget = budget

    @staticmethod
    def registry(run: RunState) -> str:
        questions = {sq.id: sq.question for sq in run.plan.sub_questions} if run.plan else {}
        lines = [f"Question: {run.question}", ""]
        for sq_id in list(questions) + sorted({f.sub_question_id for f in run.findings} - set(questions)):
            found = [f for f in run.findings if f.sub_question_id == sq_id]
            lines.append(f"## {sq_id}: {questions.get(sq_id, '')}")
            lines += [f'[{f.finding_id}] {f.claim}\n    quote: "{f.snippet}"\n    source: {f.source_title} {f.source_url}'
                      for f in found] or ["(no findings)"]
            lines.append("")
        return "\n".join(lines)

    def estimate_tokens(self, run: RunState) -> int:
        """Rough total for the writer call: prompt plus the output allowance."""
        return estimate(WRITER_SYSTEM + self.registry(run)) + WRITER_MAX_TOKENS

    async def write(self, run: RunState) -> tuple[Optional[Report], Optional[LLMResult], Optional[str]]:
        """Returns (report, llm result, problem). report is None when the caller should fall back."""
        ok, reason = self.budget.allow_writer(run.budget, self.estimate_tokens(run))
        if not ok:
            return None, None, reason
        result = await self.llm.structured(
            WRITER_SYSTEM, self.registry(run), ReportDraft, run_id=run.run_id, max_tokens=WRITER_MAX_TOKENS,
            budget=run.budget, **role("writer"),
        )
        if result.parsed is None:
            return None, result, f"writer model failed ({result.status}): {result.error}"
        report = build_report(result.parsed, run)
        if report is None:
            return None, result, "the writer's draft had no valid citations"
        return report, result, None
