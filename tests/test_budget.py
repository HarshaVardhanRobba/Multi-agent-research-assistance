"""BudgetService and Pricing in src/budget.py. No environment, no sleeping: time.time is patched."""

import pytest

import budget
from budget import BudgetService, Pricing
from config import Settings

PRICES = {"priced-model": (2.0, 8.0)}  # USD per million tokens, (input, output)

# research token ceiling = 1000 * 0.75 = 750; cost ceiling = 0.75; time ceiling = 100 - 20 = 80 s
LIMITS = dict(
    max_sub_questions=4,
    max_searches_per_sub_question=2,
    max_total_searches=3,
    max_total_tokens=1000,
    max_cost_usd=1.00,
    max_duration_seconds=100,
    max_revision_attempts=1,
    writer_reserve_fraction=0.25,
    writer_reserve_seconds=20,
)


def make_settings(prices=None, **kw) -> Settings:
    data = dict(LIMITS, model_prices=dict(PRICES if prices is None else prices))
    data.update(kw)
    return Settings(**data)


class FakeClock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(budget.time, "time", fake)
    return fake


@pytest.fixture
def svc(clock) -> BudgetService:
    return BudgetService(make_settings())


@pytest.fixture
def b(svc):
    return svc.new_budget()


# ── Pricing ──────────────────────────────────────────────────────────────


def test_empty_pricing_is_inactive_and_free():
    assert Pricing({}).active is False
    assert Pricing().cost("any", 1_000_000, 1_000_000) == 0.0


@pytest.mark.parametrize("tin, tout", [(0, 0), (1_000_000, 0), (0, 1_000_000), (1234, 567)])
def test_cost_formula(tin, tout):
    expected = tin / 1e6 * 2.0 + tout / 1e6 * 8.0
    assert Pricing(PRICES).cost("priced-model", tin, tout) == pytest.approx(expected)


def test_unknown_model_costs_nothing():
    assert Pricing(PRICES).cost("other", 50_000, 50_000) == 0.0


# ── new_budget ───────────────────────────────────────────────────────────


def test_new_budget_copies_server_limits(svc):
    nb = svc.new_budget()
    for name, value in LIMITS.items():
        assert getattr(nb, name) == value, name


def test_cost_cap_active_follows_prices(clock):
    assert BudgetService(make_settings(prices={})).new_budget().cost_cap_active is False
    assert BudgetService(make_settings()).new_budget().cost_cap_active is True


@pytest.mark.parametrize(
    "name, lower, higher",
    [("max_total_tokens", 500, 5000), ("max_total_searches", 1, 30), ("max_duration_seconds", 60, 600),
     ("max_cost_usd", 0.4, 5.0), ("max_sub_questions", 2, 10)],
)
def test_overrides_only_lower(svc, name, lower, higher):
    assert getattr(svc.new_budget({name: lower}), name) == lower
    assert getattr(svc.new_budget({name: higher}), name) == LIMITS[name]


def test_writer_reserve_cannot_be_overridden(svc):
    with pytest.raises(ValueError):
        svc.new_budget({"writer_reserve_fraction": 0.0})


# ── Clock ────────────────────────────────────────────────────────────────


def test_tick_adds_elapsed(svc, b, clock):
    svc.resume_clock(b)
    clock.advance(5)
    svc.tick(b)
    clock.advance(2.5)
    svc.tick(b)
    assert b.active_seconds == pytest.approx(7.5)


def test_downtime_is_not_charged(svc, b, clock):
    svc.resume_clock(b)
    clock.advance(10)
    svc.tick(b)
    b.last_tick_epoch = clock.now - 3 * 3600  # crashed three hours ago
    svc.resume_clock(b)
    assert b.active_seconds == pytest.approx(10)
    clock.advance(4)
    svc.tick(b)
    assert b.active_seconds == pytest.approx(14)


# ── Recording ────────────────────────────────────────────────────────────


def test_record_llm_accumulates(svc, b):
    c1 = svc.record_llm(b, "priced-model", 100, 50)
    c2 = svc.record_llm(b, "priced-model", 200, 25)
    assert (b.input_tokens, b.output_tokens, b.total_tokens) == (300, 75, 375)
    assert b.cost_usd == pytest.approx(c1 + c2)


def test_record_search(svc, b):
    for sq in ["SQ-1", "SQ-1", "SQ-2"]:
        svc.record_search(b, sq)
    assert b.searches_used == 3
    assert b.searches_by_sub_question == {"SQ-1": 2, "SQ-2": 1}


# ── Ceilings ─────────────────────────────────────────────────────────────


def test_research_ceiling(svc, b):
    assert svc.research_ceiling(b) == pytest.approx({"tokens": 750, "cost_usd": 0.75, "seconds": 80})


def test_allowed_under_every_ceiling(svc, b, clock):
    svc.resume_clock(b)
    b.input_tokens, b.cost_usd = 700, 0.70
    clock.advance(79)
    assert svc.allow_research(b) == (True, "")


@pytest.mark.parametrize("field, value, word", [("input_tokens", 750, "token"), ("cost_usd", 0.75, "cost"),
                                                ("active_seconds", 80, "time")])
def test_refused_at_each_ceiling(svc, b, field, value, word):
    setattr(b, field, value)
    ok, reason = svc.allow_research(b)
    assert ok is False and word in reason and b.exceeded_reason == reason


def test_cost_ignored_without_prices(clock):
    svc = BudgetService(make_settings(prices={}))
    nb = svc.new_budget()
    nb.cost_usd = 99
    assert svc.allow_research(nb)[0] is True


def test_refusal_is_sticky(svc, b):
    b.input_tokens = 800
    _, reason = svc.allow_research(b)
    b.input_tokens = 0
    assert svc.allow_research(b) == (False, reason)
    assert svc.allow_call(b, 1) == (False, reason)
    assert svc.allow_search(b, "SQ-9") == (False, reason)


def test_allow_call_refuses_estimate_crossing_ceiling(svc, b):
    b.input_tokens = 700
    assert svc.allow_call(b, 50) == (True, "")
    assert svc.allow_call(b, 51)[0] is False


def test_allow_search_caps(svc, b):
    svc.record_search(b, "SQ-1")
    svc.record_search(b, "SQ-1")
    assert svc.allow_search(b, "SQ-1")[0] is False
    assert svc.allow_search(b, "SQ-2") == (True, "")
    assert b.exceeded_reason is None
    svc.record_search(b, "SQ-2")
    ok, reason = svc.allow_search(b, "SQ-3")
    assert ok is False and "total" in reason


def test_writer_gets_the_reserve(svc, b):
    b.input_tokens, b.cost_usd, b.active_seconds = 800, 0.8, 85
    assert svc.allow_research(b)[0] is False
    assert svc.allow_writer(b, 200) == (True, "")
    assert svc.allow_writer(b, 201)[0] is False


def test_snapshot_deltas(svc, b):
    before = svc.snapshot(b)
    svc.record_llm(b, "priced-model", 300, 120)
    after = svc.snapshot(b)
    assert (after[0] - before[0], after[1] - before[1]) == (300, 120)
