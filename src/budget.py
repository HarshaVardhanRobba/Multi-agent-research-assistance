# Budgets are enforced here, in graph code, never in prompts.

from __future__ import annotations

import time
from typing import Callable, Optional

from config import Settings
from models import BudgetState

# Limits a request may lower. The writer reserve is server policy and cannot be overridden.
OVERRIDABLE = (
    "max_sub_questions",
    "max_searches_per_sub_question",
    "max_total_searches",
    "max_total_tokens",
    "max_cost_usd",
    "max_duration_seconds",
    "max_revision_attempts",
    "max_run_cost_usd",
)


class Pricing:
    """USD per million tokens, per model: {"model-id": (in_price, out_price)}."""

    def __init__(self, prices: Optional[dict[str, tuple[float, float]]] = None):
        self.prices = dict(prices or {})

    @property
    def active(self) -> bool:
        # With no prices the cost cap is off; token, search and time caps still apply.
        return bool(self.prices)

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price = self.prices.get(model)
        if price is None:
            return 0.0
        price_in, price_out = price
        return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


class BudgetService:
    def __init__(
        self,
        settings: Settings,
        pricing: Optional[Pricing] = None,
        clock: Optional[Callable[[], float]] = None,
    ):
        self.settings = settings
        self.pricing = pricing if pricing is not None else Pricing(settings.model_prices)
        # Looked up on every call, so patching time.time in tests takes effect.
        self.clock = clock if clock is not None else (lambda: time.time())

    # ── Creation ────────────────────────────────────────────────────────

    def new_budget(self, overrides: Optional[dict] = None) -> BudgetState:
        s = self.settings
        limits = {name: getattr(s, name) for name in OVERRIDABLE}
        for name, value in (overrides or {}).items():
            if value is None:
                continue
            if name not in limits:
                raise ValueError(f"budget override {name!r} is not allowed")
            if value < limits[name]:  # only ever lower a server limit
                limits[name] = type(limits[name])(value)
        return BudgetState(
            **limits,
            writer_reserve_fraction=s.writer_reserve_fraction,
            writer_reserve_seconds=s.writer_reserve_seconds,
            cost_cap_active=self.pricing.active,
        )

    # ── Clock ───────────────────────────────────────────────────────────

    def tick(self, b: BudgetState) -> None:
        """Charge the time since the last tick to active_seconds."""
        now = self.clock()
        if b.last_tick_epoch is not None:
            b.active_seconds += max(0.0, now - b.last_tick_epoch)
        b.last_tick_epoch = now

    def resume_clock(self, b: BudgetState) -> None:
        """Restart the clock after downtime without charging the gap."""
        b.last_tick_epoch = self.clock()

    def _elapsed(self, b: BudgetState) -> float:
        """active_seconds plus any time not yet ticked, without changing state."""
        pending = 0.0
        if b.last_tick_epoch is not None:
            pending = max(0.0, self.clock() - b.last_tick_epoch)
        return b.active_seconds + pending

    # ── Recording ───────────────────────────────────────────────────────

    def record_llm(
        self, b: BudgetState, model: str, input_tokens: int, output_tokens: int, cost_usd: Optional[float] = None
    ) -> float:
        """Charge a model call. cost_usd, when given, is the real cost reported by the gateway."""
        cost = cost_usd if cost_usd else self.pricing.cost(model, input_tokens, output_tokens)
        b.input_tokens += input_tokens
        b.output_tokens += output_tokens
        b.cost_usd += cost
        return cost

    def record_search(self, b: BudgetState, sq_id: str) -> None:
        b.searches_used += 1
        b.searches_by_sub_question[sq_id] = b.searches_by_sub_question.get(sq_id, 0) + 1

    # ── Research ceiling (limits minus the writer's reserve) ────────────

    def research_ceiling(self, b: BudgetState) -> dict[str, float]:
        """Tokens and cost keep writer_reserve_fraction back; time keeps writer_reserve_seconds back."""
        keep = 1.0 - b.writer_reserve_fraction
        return {
            "tokens": b.max_total_tokens * keep,
            "cost_usd": b.max_cost_usd * keep,
            "seconds": max(0.0, b.max_duration_seconds - b.writer_reserve_seconds),
        }

    def _stop(self, b: BudgetState, reason: str) -> tuple[bool, str]:
        b.exceeded_reason = reason
        return False, reason

    def allow_research(self, b: BudgetState) -> tuple[bool, str]:
        """Sticky: once research is refused, it stays refused for the run."""
        if b.exceeded_reason:
            return False, b.exceeded_reason
        ceiling = self.research_ceiling(b)
        if b.total_tokens >= ceiling["tokens"]:
            return self._stop(b, f"research token ceiling reached ({b.total_tokens} >= {ceiling['tokens']:.0f})")
        if b.cost_cap_active and b.cost_usd >= ceiling["cost_usd"]:
            return self._stop(b, f"research cost ceiling reached (${b.cost_usd:.4f} >= ${ceiling['cost_usd']:.4f})")
        elapsed = self._elapsed(b)
        if elapsed >= ceiling["seconds"]:
            return self._stop(b, f"research time ceiling reached ({elapsed:.1f}s >= {ceiling['seconds']:.1f}s)")
        return True, ""

    def allow_call(self, b: BudgetState, estimated_tokens: int) -> tuple[bool, str]:
        ok, reason = self.allow_research(b)
        if not ok:
            return ok, reason
        ceiling = self.research_ceiling(b)["tokens"]
        if b.total_tokens + estimated_tokens > ceiling:
            return self._stop(
                b, f"next call would pass research token ceiling ({b.total_tokens} + {estimated_tokens} > {ceiling:.0f})"
            )
        return True, ""

    def allow_search(self, b: BudgetState, sq_id: str) -> tuple[bool, str]:
        ok, reason = self.allow_research(b)
        if not ok:
            return ok, reason
        if b.searches_used >= b.max_total_searches:
            return self._stop(b, f"total search cap reached ({b.max_total_searches})")
        used = b.searches_by_sub_question.get(sq_id, 0)
        if used >= b.max_searches_per_sub_question:
            # Per sub-question only: other sub-questions may still search.
            return False, f"search cap for {sq_id} reached ({b.max_searches_per_sub_question})"
        return True, ""

    # ── Writer (full limits, so it can spend the reserve) ───────────────

    def allow_writer(self, b: BudgetState, estimated_tokens: int) -> tuple[bool, str]:
        if b.total_tokens + estimated_tokens > b.max_total_tokens:
            return False, f"writer would pass token limit ({b.total_tokens} + {estimated_tokens} > {b.max_total_tokens})"
        if b.cost_cap_active and b.cost_usd >= b.max_cost_usd:
            return False, f"cost limit reached (${b.cost_usd:.4f} >= ${b.max_cost_usd:.4f})"
        elapsed = self._elapsed(b)
        if elapsed >= b.max_duration_seconds:
            return False, f"time limit reached ({elapsed:.1f}s >= {b.max_duration_seconds:.1f}s)"
        return True, ""

    # ── Deltas ──────────────────────────────────────────────────────────

    @staticmethod
    def snapshot(b: BudgetState) -> tuple[int, int, float]:
        return b.input_tokens, b.output_tokens, b.cost_usd
