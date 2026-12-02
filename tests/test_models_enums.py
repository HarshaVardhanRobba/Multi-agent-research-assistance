"""The four status enums and TERMINAL_STATUSES.

The API, Redis JSON and evaluate.py all compare against these exact strings,
so a renamed, added or missing member must fail here first.
"""

import json

import pytest

from models import (
    TERMINAL_STATUSES,
    DecisionType,
    RunStatus,
    SourceStatus,
    SQStatus,
)

EXPECTED = {
    RunStatus: [
        "queued",
        "planning",
        "researching",
        "writing",
        "completed",
        "completed_partial",
        "failed",
        "budget_exceeded",
    ],
    SQStatus: [
        "pending",
        "in_progress",
        "needs_revision",
        "completed",
        "insufficient",
        "budget_stopped",
    ],
    SourceStatus: [
        "success",
        "no_results",
        "rate_limited",
        "paywalled",
        "timeout",
        "extraction_failed",
        "search_failed",
        "blocked",
        "domain_cap_skipped",
        "duplicate_skipped",
    ],
    DecisionType: ["approve", "revise", "skip"],
}

ENUMS = list(EXPECTED)
ALL_MEMBERS = [(enum, value) for enum, values in EXPECTED.items() for value in values]


def _member_id(param):
    return param.__name__ if isinstance(param, type) else str(param)


# ── Exact membership ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "enum, count", [(RunStatus, 8), (SQStatus, 6), (SourceStatus, 10), (DecisionType, 3)], ids=_member_id
)
def test_member_count(enum, count):
    assert len(enum) == count


@pytest.mark.parametrize("enum", ENUMS, ids=_member_id)
def test_exact_values(enum):
    # Same values, no extras, in declared order.
    assert [m.value for m in enum] == EXPECTED[enum]


@pytest.mark.parametrize("enum, value", ALL_MEMBERS, ids=_member_id)
def test_member_name_is_upper_value(enum, value):
    assert enum[value.upper()].value == value


# ── Behaves as a plain string ────────────────────────────────────────────


@pytest.mark.parametrize("enum", ENUMS, ids=_member_id)
def test_inherits_from_str(enum):
    assert issubclass(enum, str)


@pytest.mark.parametrize("enum, value", ALL_MEMBERS, ids=_member_id)
def test_member_equals_plain_string(enum, value):
    member = enum(value)
    assert member == value
    assert isinstance(member, str)


def test_example_from_spec():
    assert RunStatus.FAILED == "failed"


@pytest.mark.parametrize("enum, value", ALL_MEMBERS, ids=_member_id)
def test_json_dumps_gives_plain_word(enum, value):
    assert json.dumps(enum(value)) == f'"{value}"'


@pytest.mark.parametrize("enum, value", ALL_MEMBERS, ids=_member_id)
def test_rebuilt_from_value(enum, value):
    member = enum(value)
    assert enum(member.value) is member
    assert enum(json.loads(json.dumps(member))) is member


@pytest.mark.parametrize("enum", ENUMS, ids=_member_id)
def test_unknown_value_rejected(enum):
    with pytest.raises(ValueError):
        enum("not_a_status")


# ── Terminal statuses ────────────────────────────────────────────────────


def test_terminal_statuses_exact():
    assert TERMINAL_STATUSES == {
        RunStatus.COMPLETED, RunStatus.COMPLETED_PARTIAL, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED
    }


@pytest.mark.parametrize("value", ["completed", "completed_partial", "failed", "budget_exceeded"])
def test_terminal_contains(value):
    assert RunStatus(value) in TERMINAL_STATUSES


@pytest.mark.parametrize("value", ["queued", "planning", "researching", "writing"])
def test_non_terminal_excluded(value):
    assert RunStatus(value) not in TERMINAL_STATUSES
