# Shapes shared by every other file; all must round-trip through JSON because Redis stores RunState that way.

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── Enums ────────────────────────────────────────────────────────────────


class RunStatus(str, Enum):
    QUEUED = "queued"
    PLANNING = "planning"
    RESEARCHING = "researching"
    WRITING = "writing"
    COMPLETED = "completed"
    COMPLETED_PARTIAL = "completed_partial"
    FAILED = "failed"
    BUDGET_EXCEEDED = "budget_exceeded"  # the gateway reported the run past MAX_RUN_COST_USD


TERMINAL_STATUSES: set[RunStatus] = {
    RunStatus.COMPLETED, RunStatus.COMPLETED_PARTIAL, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED
}


class SQStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    NEEDS_REVISION = "needs_revision"
    COMPLETED = "completed"
    INSUFFICIENT = "insufficient"
    BUDGET_STOPPED = "budget_stopped"


class SourceStatus(str, Enum):
    SUCCESS = "success"
    NO_RESULTS = "no_results"
    RATE_LIMITED = "rate_limited"
    PAYWALLED = "paywalled"
    TIMEOUT = "timeout"
    EXTRACTION_FAILED = "extraction_failed"
    SEARCH_FAILED = "search_failed"
    BLOCKED = "blocked"
    DOMAIN_CAP_SKIPPED = "domain_cap_skipped"
    DUPLICATE_SKIPPED = "duplicate_skipped"


class DecisionType(str, Enum):
    APPROVE = "approve"
    REVISE = "revise"
    SKIP = "skip"


# ── Plan and evidence ────────────────────────────────────────────────────


class SubQuestion(BaseModel):
    id: str = ""  # the graph assigns ids when the planner leaves them out
    question: str = Field(min_length=10)
    rationale: str
    search_queries: list[str] = Field(min_length=1, max_length=3)
    expected_evidence: str


class Plan(BaseModel):
    objective_summary: str
    scope: str = ""
    sub_questions: list[SubQuestion] = Field(min_length=1)


class Finding(BaseModel):
    finding_id: str
    sub_question_id: str
    claim: str
    snippet: str  # verbatim supporting text from the source
    source_url: str
    source_title: str = ""
    retrieved_at: datetime = Field(default_factory=utcnow)
    origin: Literal["web", "graphrag"] = "web"


class SourceRecord(BaseModel):
    canonical_url: str
    domain: str
    title: str = ""
    status: SourceStatus
    detail: Optional[str] = None
    http_status: int | None = None
    chars: int = 0
    sub_question_id: str


# ── Model outputs ────────────────────────────────────────────────────────


class DecisionOut(BaseModel):
    """What the supervisor model returns."""

    decision: DecisionType
    reasoning: str
    refined_queries: list[str] = Field(default_factory=list, max_length=2)


class Decision(DecisionOut):
    """What the run stores. deterministic=True means graph code decided, not the model."""

    sub_question_id: str
    deterministic: bool = False
    at: datetime = Field(default_factory=utcnow)


class ReportSection(BaseModel):
    heading: str
    body: str


class ReportDraft(BaseModel):
    """What the writer model returns."""

    title: str
    summary: str
    sections: list[ReportSection] = Field(min_length=1)
    limitations: list[str] = Field(default_factory=list)


class Report(ReportDraft):
    cited_ids: list[str] = Field(default_factory=list)
    stripped_ids: list[str] = Field(default_factory=list)  # cited but unknown, removed
    uncited_sentences: list[str] = Field(default_factory=list)
    weak_support_ids: list[str] = Field(default_factory=list)
    fallback: bool = False  # True when built without the writer model
    markdown: str = ""


# ── Budget ───────────────────────────────────────────────────────────────


class BudgetState(BaseModel):
    # limits
    max_sub_questions: int
    max_searches_per_sub_question: int
    max_total_searches: int
    max_total_tokens: int
    max_cost_usd: float
    max_duration_seconds: float
    max_revision_attempts: int
    writer_reserve_fraction: float
    writer_reserve_seconds: float
    cost_cap_active: bool = False  # False when no model prices are configured
    max_run_cost_usd: float = 0.50  # ceiling on the gateway's reported cost for this run

    # counters
    searches_by_sub_question: dict[str, int] = Field(default_factory=dict)
    searches_used: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    revisions_by_sub_question: dict[str, int] = Field(default_factory=dict)
    active_seconds: float = 0.0  # wall clock spent while a worker held the run
    last_tick_epoch: float | None = None
    exceeded_reason: str | None = None
    # Read from the gateway's GET /usage/{run_id} after every agent step: the run's real cost.
    gateway_cost_usd: float = 0.0
    gateway_calls: int = 0
    gateway_failovers: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


# ── Trace ────────────────────────────────────────────────────────────────


class TraceStep(BaseModel):
    step: int
    at: datetime = Field(default_factory=utcnow)
    node: str
    agent: str | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    output: Any = Field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    error: str | None = None


# ── Run ──────────────────────────────────────────────────────────────────


class RunState(BaseModel):
    run_id: str
    question: str
    status: RunStatus = RunStatus.QUEUED
    stage: str = "initialized"  # last graph step reached, finer than status
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    budget: BudgetState
    plan: Plan | None = None
    sq_status: dict[str, SQStatus] = Field(default_factory=dict)
    # Sub-questions select picked for the current round, researched in parallel: {sq_id: pass number}.
    # Pass 1 is the first research pass, pass 2 a revision. Cleared by the supervisor.
    current_batch: dict[str, int] = Field(default_factory=dict)
    findings: list[Finding] = Field(default_factory=list)
    sources: list[SourceRecord] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    trace: list[TraceStep] = Field(default_factory=list)
    report: Report | None = None
    error: str | None = None

    attempts: int = 0  # how many times a worker has picked this run up
    done_keys: list[str] = Field(default_factory=list)  # idempotency keys of finished steps

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL_STATUSES
