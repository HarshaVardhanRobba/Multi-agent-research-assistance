# API and code map

[← Back to README](../Readme.md)

## Endpoints

All endpoints except `/health` need `Authorization: Bearer <API_AUTH_TOKEN>` and are rate-limited
(`RATE_LIMIT_PER_MINUTE` per caller; over it returns `429` with `Retry-After: 60`). Run ids are `run_` plus 12 hex
characters. Interactive docs: http://localhost:8001/docs.

| Method and path | Purpose | Response |
|---|---|---|
| `GET /health` | Liveness, no auth | `200` when Redis answers, else `503`; body has `redis`, `llm_gateway`, `graphrag`, `cost_cap_active` |
| `POST /research` | Start a run. Body: `question` (10–2000 characters) and optional `budget_overrides` (alias `budget`) with any of `max_sub_questions`, `max_searches_per_sub_question`, `max_total_searches`, `max_total_tokens`, `max_cost_usd`, `max_duration_seconds`, `max_revision_attempts`, `max_run_cost_usd`. Values above the server's limits are ignored | `202` with `run_id`, `status` and `links` to the three endpoints below |
| `GET /research/{run_id}` | Run state | status, stage, plan, per-sub-question status, counts, budget use (including `gateway_cost_usd`, `gateway_calls`, `gateway_failovers`) and the report when done; `404` if unknown |
| `GET /research/{run_id}/trace` | Full trace | every step (agent, input, output, tool calls, tokens, cost, latency), supervisor decisions, sources and findings |
| `GET /research/{run_id}/events` | Live events as server-sent events | resumes after `?after=<seq>` or the `Last-Event-ID` header; ends with `report_completed` or `run_failed` |

```bash
curl -X POST http://localhost:8001/research \
  -H "Authorization: Bearer $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"question": "How do LangGraph checkpointers persist agent state?", "budget_overrides": {"max_total_tokens": 40000}}'
# 202: {"run_id": "run_0123456789ab", "status": "queued", "links": {...}}

curl -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab
# status, per-sub-question results, budget use, and the cited report when complete

curl -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab/trace
# every step: agent, input, output, tool calls, tokens, cost, latency

curl -N -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab/events
# live server-sent events, ending with report_completed or run_failed
```

Run statuses: `queued`, `planning`, `researching`, `writing`, `completed`, `completed_partial`, `failed`,
`budget_exceeded`.

## Code map

| Path | Role |
|---|---|
| `src/api.py` | FastAPI app: auth, rate limit, the five endpoints, start-up recovery and the sweeper |
| `src/graph.py` | LangGraph state machine, per-step commit wrapper, locks, resume, gateway cost check |
| `src/agents.py` | Planner, Researcher, Supervisor, Writer, and the agent-to-request-class table (`ROLES`) |
| `src/llm.py` | Gateway client: `make_llm`, structured calls with repair and 503 handling, `fetch_usage` |
| `src/budget.py` | Token, search, time and cost caps, writer reserve |
| `src/search.py` | Tavily search; errors become statuses |
| `src/extract.py` | Safe page fetch (SSRF guard, size cap) and text extraction |
| `src/sources.py` | URL rules, quote checks, citation checks (pure functions) |
| `src/report.py` | Turns a writer draft, or the raw findings, into a checked, cited report |
| `src/graphrag_client.py` | Optional Graph RAG source: one cited answer becomes one finding |
| `src/store.py` | Redis: run state, snapshots, cache, locks, rate limits, event stream |
| `src/models.py` | Shared Pydantic models (run state, plan, findings, statuses) |
| `src/config.py` | Settings from `.env` and the start-up checks |
| `frontend/` | Streamlit UI (`app.py`) and its server-side API client |
| `scripts/` | Live checks and evaluation (see [TESTING.md](TESTING.md)) |
| `tests/` | Offline pytest suite |
