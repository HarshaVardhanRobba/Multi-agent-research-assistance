# Testing

[← Back to README](../Readme.md)

## Offline test suite

```powershell
.\.venv\Scripts\python.exe -m pytest -q                       # fake model, search and pages on fakeredis
$env:REAL_REDIS_URL="redis://localhost:6379/15"               # optional: store tests also on a real Redis (db 15 is wiped)
.\.venv\Scripts\python.exe -m pytest -q
```

275 test functions in 13 files under `tests/`, collected as 606 cases with parametrisation. Last run (2026-12-04):
576 passed, 30 skipped (the real-Redis store tests, skipped when `REAL_REDIS_URL` is unset), in 67 s. No network,
gateway or keys needed.

| File | Covers |
|---|---|
| `test_api.py` | endpoints, auth, rate limit, SSE |
| `test_budget.py` | caps, writer reserve |
| `test_config.py` | settings and start-up checks |
| `test_extract.py` | page fetch, SSRF guard, redirects, size caps |
| `test_frontend.py` | the Streamlit page and its API client |
| `test_llm.py` | gateway client and headers per agent, repair attempt, 503 and 400 handling, the per-run cost ceiling |
| `test_models_*.py` | shared models and their JSON round-trip |
| `test_search.py` | Tavily statuses |
| `test_sources.py` | URL rules, quote and citation checks |
| `test_store.py` | Redis store (fakeredis, and real Redis when `REAL_REDIS_URL` is set) |
| `test_workflow.py` | the full graph: cited report, invented quotes dropped, one revision, crash and resume, budgets, parallel research |

## Scripts against real services

| Script | Needs | What it does |
|---|---|---|
| `scripts/evaluate.py "question"` | the API running (`--url`, default `http://localhost:8001`) | Starts a run through the API and checks it: report not a code fallback, every `[F-xxx]` maps to a finding, cited pages were fetched, trace has all four agents, caps held, event stream ends cleanly. `--budget KEY=VALUE --expect-partial` tests a budget stop; `--resume RUN_ID` checks a run that was killed and resumed. Exits 0 only if every check passes; appends each run to `data/eval_results.jsonl` |
| `scripts/run_through_gateway.py "question"` | gateway, Redis, Tavily | Runs one question end to end in-process (3 sub-questions by default, `--max-sub-questions`) and prints the result, the gateway's `GET /v1/usage/{run_id}`, and which provider served each agent (from the `X-Gateway-Provider` header) |
| `scripts/check_graphrag.py "question"` | the Graph RAG stack | Checks Graph RAG health and auth (401 means `GRAPHRAG_TOKEN` does not match), then turns one answer into a finding; ends with `[ OK ]` |
| `scripts/try_planner.py "question"` | gateway | Runs only the Planner and prints the plan |

## Outage demo

`python scripts/e2e_research.py` in the [gateway repo](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway)
runs a research question through this project with the gateway's first-choice provider broken halfway. The result is
in [RESULTS.md](RESULTS.md#provider-outage-during-a-run-through-the-gateway).
