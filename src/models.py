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


TERMINAL_STATUSES: set[RunStatus] = {RunStatus.COMPLETED, RunStatus.COMPLETED_PARTIAL, RunStatus.FAILED}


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
