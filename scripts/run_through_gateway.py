r"""Manual check: run one research question end to end through the LLM gateway, in this process.

Needs the gateway (GATEWAY_URL, GATEWAY_KEY), Redis and TAVILY_API_KEY. Run from the project root:
    .\.venv\Scripts\python.exe scripts/run_through_gateway.py "How do LangGraph checkpointers persist agent state?"
    .\.venv\Scripts\python.exe scripts/run_through_gateway.py --max-sub-questions 2 "Your question"

Prints the run's result, the gateway's GET /v1/usage/{run_id} (cost and calls), and which provider served each
agent, taken from the X-Gateway-Provider response header logged by the httpx response hook in src/llm.py.
"""

import argparse
import asyncio
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from config import Settings  # noqa: E402
from graph import Orchestrator, build_services  # noqa: E402
from llm import PROVIDER_LOG, fetch_usage  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("question", nargs="?", default="How do LangGraph checkpointers persist agent state?")
    parser.add_argument("--max-sub-questions", type=int, default=3, help="keep the check cheap (default 3)")
    args = parser.parse_args()

    settings = Settings.from_env()
    problems = settings.serving_problems()
    if problems:
        print("[FAIL] fix these in .env first:\n- " + "\n- ".join(problems))
        return 1

    orch = Orchestrator(build_services(settings))
    try:
        await orch.store.ping()
    except Exception as exc:
        print(f"[FAIL] Redis at {settings.redis_url} is not reachable: {exc}")
        return 1

    run = await orch.create_run(args.question, {"max_sub_questions": args.max_sub_questions})
    print(f"Run {run.run_id}: {args.question}\nGateway: {settings.gateway_url}\n")
    await orch.execute(run.run_id)
    run = await orch.store.load(run.run_id)

    b = run.budget
    print(f"Status: {run.status.value}   stage: {run.stage}   error: {run.error or '-'}")
    print(f"Sub-questions: {', '.join(f'{k}={v.value}' for k, v in run.sq_status.items())}")
    print(f"Findings: {len(run.findings)}   cited: {len(run.report.cited_ids) if run.report else 0}   "
          f"fallback report: {run.report.fallback if run.report else '-'}")
    print(f"Tokens: {b.total_tokens:,}   searches: {b.searches_used}   active: {b.active_seconds:.1f}s")
    if b.exceeded_reason:
        print(f"Stopped early: {b.exceeded_reason}")

    print("\nGateway usage for this run (GET /v1/usage/{run_id}):")
    try:
        usage = await fetch_usage(run.run_id, feature="manual-check")
        print("  " + json.dumps(usage, indent=2).replace("\n", "\n  ") if usage else "  (no usage recorded)")
    except Exception as exc:
        print(f"  could not read usage: {exc}")
    print(f"  cost in the run's final metadata: ${b.gateway_cost_usd:.6f} over {b.gateway_calls} calls "
          f"(ceiling ${b.max_run_cost_usd:.2f})")

    print("\nWhich provider served each agent (X-Gateway-Provider):")
    mine = [e for e in PROVIDER_LOG if e["run_id"] == run.run_id]
    by_feature: dict[str, Counter] = defaultdict(Counter)
    for e in mine:
        by_feature[e["feature"]][e["provider"]] += 1
    for feature in ("planner", "researcher", "supervisor", "writer"):
        served = by_feature.get(feature)
        print(f"  {feature:<11} " + (", ".join(f"{p} x{n}" for p, n in served.most_common()) if served else "no calls"))
    for e in mine[:3]:
        print(f"  e.g. request {e['request_id']} -> {e['provider']} ({e['model']}, ${e['cost_usd']})")

    ok = run.status.value in ("completed", "completed_partial", "budget_exceeded") and bool(mine)
    print("\n[ OK ]" if ok else "\n[FAIL]")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
