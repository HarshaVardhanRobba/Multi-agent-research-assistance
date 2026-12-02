"""DecisionOut, Decision, ReportDraft, Report, BudgetState, TraceStep and RunState."""

import pytest
from pydantic import ValidationError

from models import (
    BudgetState,
    Decision,
    DecisionOut,
    DecisionType,
    Finding,
    Plan,
    Report,
    ReportDraft,
    ReportSection,
    RunState,
    RunStatus,
    SourceRecord,
    SourceStatus,
    SQStatus,
    SubQuestion,
    TraceStep,
)


def make_budget(**kw) -> BudgetState:
    data = dict(
        max_sub_questions=5,
        max_searches_per_sub_question=3,
        max_total_searches=15,
        max_total_tokens=150_000,
        max_cost_usd=1.0,
        max_duration_seconds=240,
        max_revision_attempts=1,
        writer_reserve_fraction=0.25,
        writer_reserve_seconds=45,
    )
    data.update(kw)
    return BudgetState(**data)


def make_run(**kw) -> RunState:
    data = dict(run_id="run-1", question="How does Redis persist data?", budget=make_budget())
    data.update(kw)
    return RunState(**data)


def make_finding(fid="F-001") -> Finding:
    return Finding(
        finding_id=fid,
        sub_question_id="SQ-1",
        claim="Redis can log every write.",
        snippet="AOF logs every write operation.",
        source_url="https://redis.io/docs/persistence",
    )


SECTION = ReportSection(heading="Persistence", body="Redis offers AOF and RDB [F-001].")


# ── DecisionOut / Decision ───────────────────────────────────────────────


def test_decision_out_refined_queries_default_empty():
    assert DecisionOut(decision="approve", reasoning="ok").refined_queries == []


@pytest.mark.parametrize("count", [0, 1, 2])
def test_decision_out_up_to_2_refined_queries(count):
    d = DecisionOut(decision="revise", reasoning="r", refined_queries=[f"q{i}" for i in range(count)])
    assert len(d.refined_queries) == count


def test_decision_out_more_than_2_refined_queries_rejected():
    with pytest.raises(ValidationError):
        DecisionOut(decision="revise", reasoning="r", refined_queries=["a", "b", "c"])


@pytest.mark.parametrize("value", ["approve", "revise", "skip"])
def test_decision_out_decision_is_decision_type(value):
    assert DecisionOut(decision=value, reasoning="r").decision is DecisionType(value)


@pytest.mark.parametrize("value", ["accept", "APPROVE!", "", "done"])
def test_decision_out_rejects_unknown_decision(value):
    with pytest.raises(ValidationError):
        DecisionOut(decision=value, reasoning="r")


def test_decision_deterministic_defaults_false():
    d = Decision(sub_question_id="SQ-1", decision="approve", reasoning="r")
    assert d.deterministic is False


# ── ReportDraft / Report ─────────────────────────────────────────────────


def test_report_draft_needs_at_least_one_section():
    with pytest.raises(ValidationError):
        ReportDraft(title="t", summary="s", sections=[])


def test_report_draft_sections_required():
    with pytest.raises(ValidationError):
        ReportDraft(title="t", summary="s")


def test_report_draft_limitations_default_empty():
    assert ReportDraft(title="t", summary="s", sections=[SECTION]).limitations == []


def test_report_extends_report_draft():
    assert issubclass(Report, ReportDraft)


def test_report_defaults():
    r = Report(title="t", summary="s", sections=[SECTION])
    assert r.cited_ids == []
    assert r.stripped_ids == []
    assert r.uncited_sentences == []
    assert r.weak_support_ids == []
    assert r.fallback is False
    assert r.markdown == ""


# ── BudgetState ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("tokens_in, tokens_out", [(0, 0), (10, 5), (120_000, 30_000)])
def test_budget_total_tokens(tokens_in, tokens_out):
    b = make_budget(input_tokens=tokens_in, output_tokens=tokens_out)
    assert b.total_tokens == tokens_in + tokens_out


def test_budget_total_tokens_follows_changes():
    b = make_budget()
    b.input_tokens += 7
    b.output_tokens += 3
    assert b.total_tokens == 10


def test_budget_counters_default_zero():
    b = make_budget()
    assert b.searches_used == 0
    assert b.input_tokens == 0
    assert b.output_tokens == 0
    assert b.total_tokens == 0
    assert b.cost_usd == 0.0
    assert b.active_seconds == 0.0
    assert b.searches_by_sub_question == {}
    assert b.revisions_by_sub_question == {}
    assert b.last_tick_epoch is None
    assert b.exceeded_reason is None


# ── TraceStep ────────────────────────────────────────────────────────────


def test_trace_step_defaults_empty():
    t = TraceStep(step=1, node="plan")
    assert t.input == {}
    assert t.output == {}
    assert t.tool_calls == []


def test_trace_steps_do_not_share_mutable_defaults():
    a, b = TraceStep(step=1, node="plan"), TraceStep(step=2, node="plan")
    assert a.input is not b.input
    assert a.output is not b.output
    assert a.tool_calls is not b.tool_calls
    a.input["q"] = 1
    a.tool_calls.append({"name": "search"})
    assert b.input == {}
    assert b.tool_calls == []


# ── RunState ─────────────────────────────────────────────────────────────


def test_run_state_defaults():
    r = make_run()
    assert r.status is RunStatus.QUEUED
    assert r.stage == "initialized"
    assert r.attempts == 0
    assert r.findings == []
    assert r.sources == []
    assert r.decisions == []
    assert r.trace == []
    assert r.done_keys == []
    assert r.report is None


def test_run_states_do_not_share_mutable_defaults():
    a, b = make_run(run_id="a"), make_run(run_id="b")
    a.findings.append(make_finding())
    a.sources.append(
        SourceRecord(canonical_url="https://x.org", domain="x.org", status="success", sub_question_id="SQ-1")
    )
    a.done_keys.append("plan")
    a.sq_status["SQ-1"] = SQStatus.COMPLETED
    a.budget.searches_by_sub_question["SQ-1"] = 1
    assert b.findings == []
    assert b.sources == []
    assert b.done_keys == []
    assert b.sq_status == {}
    assert b.budget.searches_by_sub_question == {}


@pytest.mark.parametrize("status", ["queued", "planning", "researching", "writing"])
def test_finished_false_for_active_statuses(status):
    assert make_run(status=status).finished is False


@pytest.mark.parametrize("status", ["completed", "completed_partial", "failed", "budget_exceeded"])
def test_finished_true_for_terminal_statuses(status):
    assert make_run(status=status).finished is True


def test_fully_populated_run_state_round_trips():
    sq = SubQuestion(
        id="SQ-1",
        question="How does Redis persist data to disk?",
        rationale="Durability matters.",
        search_queries=["redis aof", "redis rdb"],
        expected_evidence="Official docs.",
    )
    run = make_run(
        status=RunStatus.COMPLETED_PARTIAL,
        stage="writer_done",
        budget=make_budget(
            input_tokens=1200,
            output_tokens=300,
            cost_usd=0.0123,
            searches_used=2,
            searches_by_sub_question={"SQ-1": 2},
            revisions_by_sub_question={"SQ-1": 1},
            active_seconds=12.5,
            last_tick_epoch=1_764_000_000.25,
            exceeded_reason="research token ceiling reached",
        ),
        plan=Plan(objective_summary="Explain persistence.", scope="Redis 7", sub_questions=[sq]),
        sq_status={"SQ-1": SQStatus.COMPLETED},
        findings=[make_finding("F-001"), make_finding("F-002").model_copy(update={"origin": "graphrag"})],
        sources=[
            SourceRecord(
                canonical_url="https://redis.io/docs/persistence",
                domain="redis.io",
                title="Persistence",
                status=SourceStatus.SUCCESS,
                chars=5400,
                http_status=200,
                sub_question_id="SQ-1",
            ),
            SourceRecord(
                canonical_url="https://paywalled.example/a",
                domain="paywalled.example",
                status=SourceStatus.PAYWALLED,
                detail="HTTP 402",
                http_status=402,
                sub_question_id="SQ-1",
            ),
        ],
        decisions=[
            Decision(sub_question_id="SQ-1", decision="revise", reasoning="thin", refined_queries=["redis fsync"]),
            Decision(sub_question_id="SQ-1", decision="approve", reasoning="covered", deterministic=True),
        ],
        trace=[
            TraceStep(step=1, node="plan", agent="planner", input={"question": "q"}, output={"n": 1},
                      input_tokens=500, output_tokens=120, cost_usd=0.001, latency_ms=830.5),
            TraceStep(step=2, node="research", tool_calls=[{"name": "search", "query": "redis aof"}],
                      output=["F-001", "F-002"], error="one page timed out"),
        ],
        report=Report(
            title="Redis persistence",
            summary="AOF and RDB.",
            sections=[SECTION],
            limitations=["One source paywalled."],
            cited_ids=["F-001"],
            stripped_ids=["F-009"],
            uncited_sentences=["An uncited sentence with eight or more words in it."],
            weak_support_ids=["F-002"],
            fallback=True,
            markdown="# Redis persistence",
        ),
        error=None,
        attempts=2,
        done_keys=["plan", "research:SQ-1"],
    )
    raw = run.model_dump_json()
    again = RunState.model_validate_json(raw)
    assert again == run
    assert again.model_dump_json() == raw
    assert again.finished is True
    assert again.budget.total_tokens == 1500
