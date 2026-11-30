r"""Run only the planner on a question and print the plan. One model call.

Run from the project root:
    .\.venv\Scripts\python.exe scripts/try_planner.py "How does Redis persist data to disk?"
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agents import Planner  # noqa: E402
from budget import BudgetService  # noqa: E402
from config import Settings  # noqa: E402
from llm import LLM  # noqa: E402

DEFAULT_QUESTION = "What are the trade-offs between Redis RDB snapshots and AOF persistence?"


async def main() -> int:
    question = " ".join(sys.argv[1:]).strip() or DEFAULT_QUESTION
    settings = Settings.from_env()
    budgets = BudgetService(settings)
    budget = budgets.new_budget()
    planner = Planner(LLM(settings, budgets), settings)

    print(f"Question: {question}\nModel: {settings.planner_model}  (cap: {budget.max_sub_questions} sub-questions)\n")
    plan, result = await planner.plan(question, budget)
    if plan is None:
        print(f"[FAIL] {result.error}")
        return 1

    print(f"Objective: {plan.objective_summary}")
    if plan.scope:
        print(f"Scope: {plan.scope}")
    for sq in plan.sub_questions:
        print(f"\n{sq.id}: {sq.question}")
        print(f"  why: {sq.rationale}")
        print(f"  evidence: {sq.expected_evidence}")
        for q in sq.search_queries:
            print(f"  search: {q}")
    print(f"\ntokens: {budget.input_tokens} in, {budget.output_tokens} out; attempts: {result.attempts}; "
          f"cost: ${budget.cost_usd:.6f}; {result.latency_ms:.0f} ms")
    print("[ OK ]")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
