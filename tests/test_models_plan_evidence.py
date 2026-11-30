"""SubQuestion, Plan, Finding and SourceRecord: validation rules, defaults and JSON round-trips."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from models import Finding, Plan, SourceRecord, SourceStatus, SubQuestion


def make_sq(**kw) -> SubQuestion:
    data = dict(
        id="SQ-1",
        question="How does Redis persist data to disk?",
        rationale="Durability matters for resume.",
        search_queries=["redis persistence"],
        expected_evidence="Docs describing AOF and RDB.",
    )
    data.update(kw)
    return SubQuestion(**data)


def make_finding(**kw) -> Finding:
    data = dict(
        finding_id="F-001",
        sub_question_id="SQ-1",
        claim="Redis can log every write to an append-only file.",
        snippet="The AOF persistence logs every write operation received by the server.",
        source_url="https://redis.io/docs/persistence",
    )
    data.update(kw)
    return Finding(**data)


def make_source(**kw) -> SourceRecord:
    data = dict(
        canonical_url="https://redis.io/docs/persistence",
        domain="redis.io",
        status=SourceStatus.SUCCESS,
        sub_question_id="SQ-1",
    )
    data.update(kw)
    return SourceRecord(**data)


# ── SubQuestion ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("question", ["", "short", "123456789"])
def test_subquestion_question_under_10_chars_rejected(question):
    with pytest.raises(ValidationError):
        make_sq(question=question)


def test_subquestion_question_of_10_chars_accepted():
    assert make_sq(question="1234567890").question == "1234567890"


@pytest.mark.parametrize("count", [1, 2, 3])
def test_subquestion_search_queries_1_to_3_accepted(count):
    assert len(make_sq(search_queries=[f"q{i}" for i in range(count)]).search_queries) == count


@pytest.mark.parametrize("count", [0, 4])
def test_subquestion_search_queries_0_or_4_rejected(count):
    with pytest.raises(ValidationError):
        make_sq(search_queries=[f"q{i}" for i in range(count)])


def test_subquestion_id_defaults_to_empty_string():
    sq = SubQuestion(
        question="How does Redis persist data to disk?",
        rationale="r",
        search_queries=["q"],
        expected_evidence="e",
    )
    assert sq.id == ""


@pytest.mark.parametrize("field", ["rationale", "expected_evidence"])
def test_subquestion_required_fields(field):
    data = make_sq().model_dump()
    del data[field]
    with pytest.raises(ValidationError) as err:
        SubQuestion(**data)
    assert field in str(err.value)


# ── Plan ─────────────────────────────────────────────────────────────────


def test_plan_empty_sub_questions_rejected():
    with pytest.raises(ValidationError):
        Plan(objective_summary="o", scope="s", sub_questions=[])


def test_plan_scope_defaults_to_empty_string():
    plan = Plan(objective_summary="o", sub_questions=[make_sq()])
    assert plan.scope == ""


# ── Finding ──────────────────────────────────────────────────────────────


def test_finding_origin_defaults_to_web():
    assert make_finding().origin == "web"


def test_finding_origin_accepts_graphrag():
    assert make_finding(origin="graphrag").origin == "graphrag"


@pytest.mark.parametrize("origin", ["Web", "pdf", "", "arxiv"])
def test_finding_origin_rejects_other_values(origin):
    with pytest.raises(ValidationError):
        make_finding(origin=origin)


def test_finding_retrieved_at_defaults_to_aware_utc_now():
    before = datetime.now(timezone.utc)
    f = make_finding()
    after = datetime.now(timezone.utc)
    assert f.retrieved_at.tzinfo is not None
    assert f.retrieved_at.utcoffset() == timedelta(0)
    assert before <= f.retrieved_at <= after


@pytest.mark.parametrize("field", ["finding_id", "sub_question_id", "claim", "snippet", "source_url"])
def test_finding_required_fields(field):
    data = make_finding().model_dump()
    del data[field]
    with pytest.raises(ValidationError) as err:
        Finding(**data)
    assert field in str(err.value)


# ── SourceRecord ─────────────────────────────────────────────────────────


def test_source_status_required():
    data = make_source().model_dump()
    del data["status"]
    with pytest.raises(ValidationError):
        SourceRecord(**data)


def test_source_status_must_be_valid():
    with pytest.raises(ValidationError):
        make_source(status="not_a_status")


def test_source_status_accepts_plain_string():
    assert make_source(status="paywalled").status is SourceStatus.PAYWALLED


def test_source_defaults():
    s = make_source()
    assert s.chars == 0
    assert s.detail is None
    assert s.http_status is None


# ── JSON round-trips (Redis stores everything this way) ──────────────────


@pytest.mark.parametrize(
    "obj",
    [
        make_sq(),
        make_sq(id="", search_queries=["a", "b", "c"]),
        Plan(objective_summary="o", scope="s", sub_questions=[make_sq(), make_sq(id="SQ-2")]),
        make_finding(),
        make_finding(origin="graphrag", source_title="Paper"),
        make_source(),
        make_source(status=SourceStatus.PAYWALLED, detail="HTTP 402", http_status=402, chars=10),
    ],
    ids=lambda o: type(o).__name__,
)
def test_round_trip(obj):
    again = type(obj).model_validate_json(obj.model_dump_json())
    assert again == obj
