r"""Final evaluation (build guide Part 12): run a question through the live API and check the result.

Run from the project root in PowerShell, with the API up (docker compose up -d):
    .\.venv\Scripts\python.exe scripts/evaluate.py "Your research question"
    .\.venv\Scripts\python.exe scripts/evaluate.py --resume run_0123456789ab
    .\.venv\Scripts\python.exe scripts/evaluate.py "Question" --budget max_total_tokens=5000 --expect-partial

Exit code 0 only if every check passes. Each run is also appended to data/eval_results.jsonl (for Part 13).
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from config import Settings  # noqa: E402

CITE = re.compile(r"\[(F-\d+(?:\s*,\s*F-\d+)*)\]")
DEADLINE_SECONDS = 300


class Checks:
    def __init__(self):
        self.results: list[tuple[bool, str]] = []

    def check(self, ok: bool, label: str, detail: str = "") -> bool:
        self.results.append((bool(ok), label))
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))
        return bool(ok)

    @property
    def passed(self) -> bool:
        return all(ok for ok, _ in self.results)


def parse_budget(items: list[str]) -> dict:
    out = {}
    for item in items:
        key, _, value = item.partition("=")
        out[key.strip()] = float(value) if "." in value else int(value)
    return out


def follow_events(client: httpx.Client, run_id: str, started: float) -> tuple[list[dict], float]:
    """Stream the run's events until it ends, printing the stages. Returns (events, seconds at the end)."""
    events: list[dict] = []
    remaining = DEADLINE_SECONDS - (time.monotonic() - started)
    try:
        with client.stream("GET", f"/research/{run_id}/events", timeout=httpx.Timeout(10, read=max(remaining, 1))) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:])
                events.append(event)
                data = event.get("data") or {}
                extra = ", ".join(f"{k}={v}" for k, v in data.items() if k in
                                  ("sub_question", "sub_questions", "pass", "findings", "decision", "decisions",
                                   "cited", "fallback", "stopped", "error"))
                print(f"  {time.monotonic() - started:6.1f}s  {event['type']}" + (f"  {extra}" if extra else ""))
                if event["type"] in ("report_completed", "run_failed"):
                    break
                if time.monotonic() - started > DEADLINE_SECONDS:
                    break
    except httpx.ReadTimeout:
        print("  (event stream timed out)")
    return events, time.monotonic() - started


def check_run(checks: Checks, state: dict, trace: dict, events: list[dict], expect_partial: bool) -> None:
    report = state.get("report") or {}
    findings = {f["finding_id"]: f for f in trace["findings"]}
    budget = state["budget"]

    if expect_partial:
        checks.check(state["status"] == "completed_partial", "run ended completed_partial", state["status"])
        checks.check(budget["tokens_used"] <= budget["max_total_tokens"], "tokens at or under the cap",
                     f"{budget['tokens_used']} / {budget['max_total_tokens']}")
        limits = " ".join(report.get("limitations", []))
        checks.check("stopped early" in limits or "budget" in limits, "report says research stopped early")
        checks.check(bool(events) and events[-1]["type"] == "report_completed", "event stream ends with report_completed")
        return

    checks.check(state["status"] == "completed", "run status is completed", state["status"])
    checks.check(bool(report) and not report.get("fallback"), "report is not a code fallback")

    text = "\n".join([report.get("summary", "")] + [s["body"] for s in report.get("sections", [])])
    used = {i.strip() for group in CITE.findall(text) for i in group.split(",")}
    checks.check(bool(used), "report contains citations", f"{len(used)} distinct ids")
    checks.check(used <= set(findings), "every [F-xxx] in the text is a validated finding",
                 ", ".join(sorted(used - set(findings))) or "")
    checks.check(not (set(report.get("stripped_ids", [])) & used), "no invented ids left in the text")

    steps = trace["steps"]
    for node in ("planner", "researcher", "supervisor", "writer"):
        mine = [s for s in steps if s["node"] == node]
        checks.check(bool(mine) and all(s["latency_ms"] > 0 for s in mine),
                     f"trace has {node} steps with latency", f"{len(mine)} step(s)")
    for node in ("planner", "writer"):
        tokens = sum(s["input_tokens"] + s["output_tokens"] for s in steps if s["node"] == node)
        checks.check(tokens > 0, f"{node} steps record tokens", str(tokens))

    fetched = {s["canonical_url"] for s in trace["sources"] if s["status"] == "success"}
    web_refs = {findings[i]["source_url"] for i in used if i in findings and findings[i]["origin"] == "web"}
    checks.check(web_refs <= fetched, "every cited web reference was really fetched",
                 f"{len(web_refs)} url(s)" + (f"; missing {sorted(web_refs - fetched)}" if web_refs - fetched else ""))

    checks.check(budget["tokens_used"] <= budget["max_total_tokens"], "tokens under the cap",
                 f"{budget['tokens_used']} / {budget['max_total_tokens']}")
    checks.check(budget["searches_used"] <= budget["max_total_searches"], "searches under the cap",
                 f"{budget['searches_used']} / {budget['max_total_searches']}")
    checks.check(bool(events) and events[-1]["type"] == "report_completed", "event stream ends with report_completed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question", nargs="?", help="the research question")
    parser.add_argument("--resume", metavar="RUN_ID", help="check a run that was killed and resumed")
    parser.add_argument("--budget", action="append", default=[], metavar="KEY=VALUE", help="budget_overrides entry")
    parser.add_argument("--expect-partial", action="store_true", help="budget test: expect completed_partial")
    parser.add_argument("--url", default="http://localhost:8001")
    args = parser.parse_args()
    if not args.question and not args.resume:
        parser.error("give a question or --resume RUN_ID")

    settings = Settings.from_env()
    headers = {"Authorization": f"Bearer {settings.api_auth_token}"}
    checks = Checks()
    with httpx.Client(base_url=args.url, headers=headers, timeout=30) as client:
        started = time.monotonic()
        if args.resume:
            run_id = args.resume
            print(f"Checking resumed run {run_id}")
        else:
            body: dict = {"question": args.question}
            if args.budget:
                body["budget_overrides"] = parse_budget(args.budget)
            resp = client.post("/research", json=body)
            accepted = time.monotonic() - started
            if not checks.check(resp.status_code == 202, "POST /research returned 202", f"{resp.status_code}"):
                print(resp.text[:500])
                return 1
            checks.check(accepted < 2.0, "202 came back immediately", f"{accepted:.2f}s")
            run_id = resp.json()["run_id"]
            print(f"Run {run_id}: {args.question}")

        events, elapsed = follow_events(client, run_id, started)
        state = client.get(f"/research/{run_id}").json()
        trace = client.get(f"/research/{run_id}/trace").json()

        print("\nChecks")
        if args.resume:
            checks.check(state["attempts"] >= 2, "run was resumed (attempts >= 2)", str(state["attempts"]))
            planners = [s for s in trace["steps"] if s["node"] == "planner"]
            checks.check(len(planners) == 1, "plan was not redone", f"{len(planners)} planner step(s)")
            types = [e["type"] for e in events]
            checks.check("run_resumed" in types, "event history shows run_resumed")
        else:
            checks.check(elapsed <= DEADLINE_SECONDS, "finished within 300 seconds", f"{elapsed:.1f}s")
        check_run(checks, state, trace, events, args.expect_partial)

    b = state["budget"]
    record = {
        "run_id": run_id, "question": state["question"], "status": state["status"], "passed": checks.passed,
        "seconds": round(elapsed, 1) if not args.resume else None, "active_seconds": b["active_seconds"],
        "tokens": b["tokens_used"], "cost_usd": b["cost_usd"], "searches": b["searches_used"],
        "findings": state["counts"]["findings"], "cited": len((state.get("report") or {}).get("cited_ids", [])),
        "mode": "resume" if args.resume else ("budget" if args.expect_partial else "normal"),
    }
    out = ROOT / "data" / "eval_results.jsonl"
    out.parent.mkdir(exist_ok=True)
    with out.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    print(f"\n{'ALL CHECKS PASSED' if checks.passed else 'SOME CHECKS FAILED'}  "
          f"({sum(ok for ok, _ in checks.results)}/{len(checks.results)})  "
          f"tokens={b['tokens_used']} cost=${b['cost_usd']:.4f} searches={b['searches_used']} "
          f"findings={record['findings']} cited={record['cited']}")
    return 0 if checks.passed else 1


if __name__ == "__main__":
    sys.exit(main())
