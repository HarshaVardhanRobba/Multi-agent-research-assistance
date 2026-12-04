# Multi-Agent Research Assistant

> A multi-agent system that takes a research question and returns a fully cited report, with durable run state,
> per-run cost caps, and a step-level trace for every run. Every model call goes through the
> [self-healing LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway).

---

## Result

**Direct model calls (measured 2026-11-30, before the gateway).** `gpt-4o-mini` for every role, Tavily search,
default budgets (150k tokens, 15 searches, $1.00, 240 s). Each run was checked by `scripts/evaluate.py`: report not
a code fallback, every `[F-xxx]` maps to a validated finding, every cited web page was actually fetched, trace has
planner, researcher, supervisor and writer steps, caps respected, event stream ends cleanly.

| Metric | Sub-questions in parallel (current) | One at a time (earlier build) |
|---|---|---|
| Runs measured | 8 | 5 |
| Runs passing every evaluation check | 8 / 8 | 5 / 5 |
| Median time, question to cited report | 67.8 s (range 57.8–85.9 s) | 169.9 s (range 150.7–196.8 s) |
| Median tokens per run | 61,780 (39k–95k) | 56,160 (42k–65k) |
| Median cost per run | $0.012 ($0.008–$0.018) | $0.011 ($0.008–$0.012) |
| Median web searches per run | 11.5 (cap 15) | 11 (cap 15) |
| Median cited findings per report | 36 | 30 |
| Citations pointing at unknown findings left in the text | 0 | 0 |

**Through the gateway, with the first-choice provider broken mid-run.** Groq (the gateway's first choice) was
broken during a research run (`scripts/e2e_research.py` in the gateway repo):

| Metric | Value |
|---|---|
| Run outcome | completed, in 48 s |
| Gateway calls | 29 |
| Calls served by OpenAI after failover | 28 |
| Run cost | $0.028 |
| Cost attribution | the gateway's dashboard showed cost by feature for planner, researcher, supervisor and writer separately |

| Property | How it holds | Evidence |
|---|---|---|
| Citation validity | Unknown citation ids are stripped in code and listed in the report's verification notes | offline tests + every live run above |
| Run durability | State, snapshot and active-run set commit to Redis in one transaction per step; a restarted worker resumes from the last committed step | offline crash-and-resume tests; one live run killed by a container rebuild resumed as attempt 2 without re-planning. A formal kill test was not run |
| Cost enforcement | Token, search, time and cost caps checked in graph code before every search and model call, with a reserve kept for the writer; the run's dollar ceiling is read from the gateway after every agent step | offline budget and gateway-cost tests |
| Provider outages | The gateway retries and fails over; this project does not retry on top of it | the outage run above |
| Debuggability | Every step's input, output, tool calls, tokens, cost and latency via `GET /research/{id}/trace` | every live run above |

Not measured: p95 latency (too few runs), behaviour under concurrent users, report quality beyond the automated
citation checks, and the parallel-run table above repeated through the gateway.

<!--
## Screenshots

Add the PNGs under docs/screenshots/, then remove this comment wrapper.

![Streamlit UI during a run: each agent step appears live](docs/screenshots/ui-running.png)
![A finished report with [F-xxx] citations and its reference list](docs/screenshots/report-citations.png)
![The run trace: agent, tool calls, tokens, cost and latency per step](docs/screenshots/run-trace.png)
-->

---

## Overview

Most agent demos work once, on one machine, with one question. They forget where they were if the process dies,
have no ceiling on spend, and give no way to find out why an answer is bad. This project is built around the three
properties that fix that: **durable state**, **enforced budgets**, and **step-level tracing**.

A question comes in through a REST API. A Planner splits it into sub-questions, one Researcher per sub-question
searches the live web, a Supervisor approves, skips or sends work back once, and a Writer assembles a cited report.
Every run is saved to Redis after each step, so a crashed process picks up from the last finished step. Every
citation in the report is checked against a real finding in code. Every run has a trace endpoint showing what each
agent received, produced and spent.

| Common failure in agent systems | What this project does instead |
|---|---|
| Agents defined by personality ("you are a world-class researcher"), so hand-offs break silently | Every agent returns a typed Pydantic schema through a forced function call; invalid output gets one repair attempt |
| Budgets written into prompts ("be efficient") | Caps on sub-questions, searches, tokens, time and dollars are checked in graph code; a prompt cannot override them |
| A failed search or fetch raises and kills the run | Failures become typed source statuses (`no_results`, `rate_limited`, `paywalled`, `timeout`, `blocked`, ...) the Supervisor can route around |
| The model decides when it is done | The Planner's plan is the completion target; revisions are capped at one in code |
| A provider outage kills the run | The LLM gateway retries and fails over between providers; agents never name a real model |
| No way to see why an answer is bad | Every step's input, output, tool calls, tokens, cost and latency is stored and served by `GET /research/{id}/trace` |

---

## System Architecture

```
+-------------------+      POST /research  (202 + run_id)      +-----------------------------+
|                   | ---------------------------------------> |        FastAPI Layer        |
|    API Client     |      GET  /research/{id}                 |  - Bearer token auth        |
| (Streamlit UI,    | <--------------------------------------- |    (secrets.compare_digest) |
|  curl, scripts)   |      GET  /research/{id}/trace           |  - Rate limit (Redis count) |
|                   | <======= GET /research/{id}/events ===== |  - SSE event stream         |
+-------------------+          (SSE, resumable by seq)         +--------------+--------------+
                                                                               |
                                               create_run / schedule / recover() + sweeper
                                               lock (SET NX + token) + heartbeat per run
                                                                               v
+-----------------------------------------------------------------------------------------------+
|                         LangGraph State Machine  (Orchestrator, graph.py)                     |
|                                                                                               |
|  [Planner] --> [Select batch] --> [Researcher x N in parallel] --> [Supervisor x N]           |
|                   ^    |            one per sub-question             |                        |
|                   |    |            (MAX_PARALLEL_RESEARCH)          | approve / skip /       |
|                   |    |                                             | revise (max 1, code)   |
|                   +----|---------------------------------------------+                        |
|                        |                                                                      |
|                        +-- all sub-questions done OR budget gone --> [Writer] --> END         |
|                                                    (cited report, or code fallback report)    |
|                                                                                               |
|  Every node runs through one wrapper:  check lock -> reuse snapshot if step already done ->   |
|  tick active clock -> run -> trace step (tokens, cost, latency, tool calls) ->                |
|  read run cost from the gateway (GET /v1/usage/{run_id}) ->                                   |
|  commit state + snapshot in ONE Redis transaction -> emit event                               |
|                                                                                               |
|  BudgetService (budget.py): token / search / time / cost caps checked in code before every    |
|  search and model call; a reserve is kept for the Writer; downtime is never charged.          |
+-------+-----------------------+-------------------------+-------------------------+-----------+
        |                       |                         |                         |
        | persist after         | structured calls        | search + fetch          | 2nd source
        | EVERY node            | (forced function call,  | (Researcher only)       | (Researcher,
        |                       |  Pydantic-validated)    |                         |  pass 1)
        v                       v                         v                         v
+---------------------+ +----------------------+ +-------------------------+ +------------------------+
|  Redis 7 (AOF on)   | | LLM gateway (llm.py) | |  Tavily Search API      | | arxiv-graphrag service |
| - Run state JSON    | | - Planner: smart     | |  (search.py, in thread) | | (graphrag_client.py)   |
| - Step snapshots    | | - Researcher: fast   | |           |             | | POST /ask + X-API-Key  |
| - Active-runs set   | | - Supervisor: fast   | |           v             | |   |                    |
| - Per-run cache     | | - Writer: smart      | |  Web pages (extract.py) | |   v                    |
|   (search, pages)   | | - X-Feature = role,  | | - SSRF guard, re-checked| | FastAPI :8002          |
| - Run locks         | |   X-Run-Id = run id  | |   on every redirect hop | |  +- Neo4j (graph)      |
| - Rate-limit counts | | - 1 repair attempt,  | | - httpx, size cap       | |  +- Postgres/pgvector  |
| - Event list +      | |   503 retried once;  | | - trafilatura text      | | cited arXiv passage -> |
|   Pub/Sub channel   | |   gateway fails over | | - quotes verified       | |   one finding          |
+---------------------+ +----------------------+ +-------------------------+ +------------------------+
```

How a run flows:
1. `POST /research` stores a queued run in Redis, emits `run_queued` and schedules it; the client gets a run id at once.
2. The Planner turns the question into up to 5 sub-questions with search queries.
3. Select picks every open sub-question; one Researcher per sub-question runs at the same time. Each one searches
   Tavily, fetches pages through the SSRF guard, asks the model for claims with exact quotes, and keeps a claim only
   if its quote is really on the page. On pass 1 it can also ask the GraphRAG service.
4. The Supervisor approves, skips, or asks for one revision with new queries; code decides alone when the revision
   limit, searches or budget are used up.
5. The Writer sees only the finding registry. Code strips any citation to an unknown finding, adds known
   limitations, and falls back to a report built from the findings if the writer fails.
6. Every step is committed to Redis with a snapshot, so a killed worker's run is picked up by the sweeper and
   continues from the last finished step. Events stream to the client over SSE.

### How model calls reach a provider

Agents name a **request class**, never a model. The gateway maps the class to a real provider and model, retries,
and fails over when a provider breaks. No provider key lives in this project.

| Agent | Request class | `X-Feature` |
|---|---|---|
| Planner | `smart` | `planner` |
| Researcher (claim extraction) | `fast` | `researcher` |
| Supervisor | `fast` | `supervisor` |
| Writer | `smart` | `writer` |

Every call also sends `X-Run-Id: <run_id>` and a fresh `X-Request-Id`. After every agent step the graph calls the
gateway's `GET /v1/usage/{run_id}`; once the reported cost reaches `MAX_RUN_COST_USD`, research stops like any other
budget (if the writer step pushed it over, the run ends as `budget_exceeded`). If the usage call fails, the run
carries on and the token caps still apply. A gateway `503` (every provider degraded) is waited out once, using
`Retry-After` capped at 30 s; a `400` is logged with its request id as a client bug.

---

## How This Project and the GraphRAG Project Work Together

Two separate projects, two separate jobs. This project answers **open questions from the live web**. The
arxiv-graphrag project answers **questions about a fixed set of arXiv papers** it has already read and stored as a
knowledge graph. This project can call it as a second, optional evidence source.

| | Multi-Agent Research Assistant (this project) | arxiv-graphrag (separate project) |
|---|---|---|
| Purpose | Research any question and return a fully cited report | Answer questions about a curated arXiv paper collection |
| Knowledge source | The live web, found through Tavily at question time | arXiv papers ingested ahead of time (default topic: retrieval-augmented generation) |
| How it finds evidence | Search, fetch pages, extract claims with exact quotes | Vector search over paper chunks (Postgres + pgvector) and graph search over extracted entities and relations (Neo4j) |
| Output | A multi-section report; every claim cites a finding `[F-001]` that links to a fetched page | One answer citing paper chunk ids, with a citation check |
| Freshness | As fresh as the web today | Only as fresh as the last ingest |
| Strength | Breadth: any topic, many sources | Depth: connections between papers, methods and concepts |
| Runs as | API on port 8001, UI on 8502, Redis (Docker) | API on port 8002, UI on 8501, Neo4j, Postgres (Docker) |

### Where GraphRAG is called

GraphRAG is used **only by the Researcher**, **only on research pass 1** of each sub-question (not on revisions),
**once per sub-question**, after the web research for that sub-question has finished, and only when `GRAPHRAG_URL`
is set. Planner, Supervisor and Writer never call it.

```
 Question
    |
    v
 [1 Planner] --------- gateway (smart) ---> 2-5 sub-questions, each with 1-3 search queries
    |
    v
 [2 Select] ---------- picks every open sub-question (up to MAX_PARALLEL_RESEARCH) for this round
    |
    v
 [3 Researcher, one per sub-question, all at the same time]
    |
    |   3a  Web path (every pass)
    |       for each query:  Tavily search --> URL policy (no duplicates, max 2 pages per domain)
    |                          --> fetch page (SSRF guard, size cap) --> trafilatura text
    |                          --> gateway (fast) extract: up to 3 claims, each with an exact quote
    |                          --> keep a claim ONLY if its quote is really on the page
    |                          --> finding  origin="web",  source_url = the fetched page
    |
    |   3b  GraphRAG path (pass 1 only, when GRAPHRAG_URL is set)  <-- THE CONNECTION POINT
    |       POST {GRAPHRAG_URL}/ask   {"question": <the sub-question>, "top_k": 5, "hops": 2}
    |       header X-API-Key: GRAPHRAG_TOKEN
    |                          |
    |                          v
    |       arxiv-graphrag: route the question -> vector search (pgvector) and/or graph search (Neo4j)
    |                       -> generate an answer citing paper chunks -> check its own citations
    |                          |
    |                          v
    |       accepted only if citations_ok is true and the answer was not redirected
    |       (skipped if a budget already stopped this research pass)
    |                          --> finding  origin="graphrag"
    |                              claim      = first sentence of the GraphRAG answer
    |                              snippet    = the cited paper passage, verbatim
    |                              source_url = https://arxiv.org/abs/<paper id>
    |
    v
 Findings registry  F-001, F-002, ...  (web and GraphRAG findings together, numbered across the run)
    |
    v
 [4 Supervisor] ------ gateway (fast) ----> approve / skip / revise once (revision = web path only)
    |
    v  (loop back to Select until every sub-question is closed or a budget runs out)
 [5 Writer] ---------- gateway (smart) ---> report that cites findings, e.g. "... [F-007]"
    |
    v
 Code checks citations, adds limitations, renders references:
    - [F-003] Redis persistence docs. https://redis.io/docs/... (retrieved 2026-11-30)
    - [F-007] DuetRAG: Collaborative Retrieval-Augmented Generation (graphrag). https://arxiv.org/abs/2405.13002 (retrieved 2026-11-30)
```

### What the GraphRAG output becomes in this project

| GraphRAG `/ask` response field | Used as |
|---|---|
| `answer` (first sentence, citation markers removed) | the finding's `claim` |
| `citations` -> first cited entry in `passages` | which paper passage backs the claim |
| passage `text` (title, author and date lines removed) | the finding's `snippet` (the quote) |
| passage `doc_id` | `source_url` = `https://arxiv.org/abs/<doc_id>` |
| `Title:` line of the passage | `source_title` |
| `citations_ok` false, or `redirected` true | rejected: no finding is added |

A GraphRAG finding is treated like any other: the Supervisor sees it when judging coverage, the Writer may cite it,
and the reference list labels it `(graphrag)`. Web findings must pass the exact-quote check against the page this
project fetched; GraphRAG findings rely on GraphRAG's own citation check, because the passage comes from GraphRAG's
store, not from a page this project downloaded.

### When GraphRAG is off or fails

- `GRAPHRAG_URL` empty: step 3b is skipped. Everything else works the same.
- GraphRAG down, slow (30 s timeout), wrong key (401), or no usable cited answer: the Researcher records a
  `graphrag` tool call in the trace with the outcome and carries on. A run never fails because of GraphRAG.

---

## Stack

| Layer | Technology |
|---|---|
| Agent orchestration | LangGraph |
| LLM calls | `langchain-openai` `ChatOpenAI` pointed at the self-healing LLM gateway (OpenAI-compatible), request classes `fast` / `smart` |
| Live search | Tavily |
| Page extraction | httpx + trafilatura, with an SSRF guard re-checked on every redirect |
| Optional second source | arxiv-graphrag service over HTTP |
| Run state persistence | Redis 7 (AOF) |
| API | FastAPI + server-sent events |
| UI | Streamlit |
| Schema validation | Pydantic |

---

## Key Design Decisions

**Budgets live in graph code, not in prompts.** Sub-questions, searches, tokens, active time and cost are checked in
code before every search and model call; the gateway's dollar figure is checked after every step. A prompt
instruction to "be efficient" is not a budget. Cost behaviour is deterministic and testable.

**Agents are schemas, not personalities.** Every agent is a prompt, a tool set and a typed Pydantic output schema.
Every hand-off is machine-checkable, so failures are specific enough to debug.

**Search failures are typed states, not exceptions.** Search and fetch return a status (`no_results`,
`rate_limited`, `paywalled`, `timeout`, `blocked`, ...) the Supervisor can route around. One failed search does not
kill the run.

**Revision is capped at one.** The Supervisor can send a sub-question back once. Unlimited revision loops are how a
single run costs twelve dollars. The cap is in the graph, not in the prompt.

**Agents name a request class, not a model.** Provider choice, retries and failover belong to the gateway. This
project sets `max_retries=0` so the two layers never retry on top of each other, and takes each call's cost from the
gateway (`X-Gateway-Cost-USD`) and the run's total from `/v1/usage/{run_id}` instead of estimating it locally.

---

## What Did Not Work

**Using model judgment to cap revisions.** The first Supervisor decided whether another revision was "worth it." It
almost always said yes. The fix was a hard cap of one revision in the graph, with the decision taken away from the
model.

**Trusting search snippets.** The first Researcher passed search snippets straight to the Writer. Snippets are
truncated and often misleading. The fix was to fetch and extract the full page and use that as the finding body.
This added roughly 800 ms per finding and was worth it.

**Letting the writer validate its own citations.** The first Writer prompt asked the model to cite only sources it
had received. It cited sources it had not received. The fix was to extract every citation marker from the report and
check it against the finding store in code before the response is returned.

---

## Resume Line

Built a multi-agent research system (LangGraph, Tavily, a self-healing multi-provider LLM gateway) with supervisor
and worker topology, durable run state in Redis that resumes after a process kill, per-run token, search, time and
dollar caps, and step-level tracing exposed through an API [median 68 s and $0.012 per fully cited report; 8/8
evaluation runs passed every citation and trace check; parallel research cut median latency 2.5x; a run with the
first-choice provider broken mid-run still completed in 48 s through automatic failover].

---

## Setup

Needs Docker, Python 3.13, a Tavily key, and the
[self-healing LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) running with a
`research-assistant` tenant key. Provider keys (OpenAI, Anthropic, Gemini, Groq) live only in the gateway.

```powershell
docker network create llm-net             # once; shared with the gateway's compose stack
cp .env.example .env                      # then fill in the values below
python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements.txt
docker compose up -d                      # Redis, the API on :8001, the UI on 127.0.0.1:8502
```

| Variable | Value | Required |
|---|---|---|
| `API_AUTH_TOKEN` | 16+ characters, not a placeholder, e.g. `openssl rand -hex 24` | yes, the API will not start without it |
| `GATEWAY_URL` | `http://localhost:8000/v1` on the host. `docker-compose.yml` sets `http://gateway:8000/v1` for the API container | yes |
| `GATEWAY_KEY` | the gateway's `research-assistant` tenant key (from its `GATEWAY_KEYS`) | yes |
| `TAVILY_API_KEY` | your Tavily key | not checked at start-up, but live search fails without it |
| `GRAPHRAG_URL` | `http://127.0.0.1:8002` on the host; the API container uses `http://host.docker.internal:8002` | no; empty turns GraphRAG off |

Quick checks before a full run:

```powershell
.\.venv\Scripts\python.exe scripts/try_planner.py "How does Redis persist data to disk?"   # one smart call through the gateway
.\.venv\Scripts\python.exe scripts/check_graphrag.py "How does DuetRAG improve retrieval-augmented generation?"   # optional, must end with [ OK ]
```

Open **http://localhost:8502**, type a question and press *Start research*. The page shows each step live, then the
cited report (downloadable as Markdown), the sub-questions with the supervisor's decisions, every finding with its
quote, every source with its fetch status, and the step-by-step trace. The UI calls the API server-side, so the
token stays out of the browser.

### Connecting GraphRAG

1. Start the GraphRAG stack in its own folder: `docker compose up -d` (backend on 8002, UI on 8501).
2. Optional but recommended: put the same random value in GraphRAG's `.env` as `API_KEY=` and in this project's
   `.env` as `GRAPHRAG_TOKEN=`, then recreate GraphRAG's containers:
   `docker compose up -d --force-recreate backend frontend` (a plain restart does not reload `.env`).
3. In this project's `.env`: `GRAPHRAG_URL=http://127.0.0.1:8002`. To turn GraphRAG off only inside Docker, set
   `GRAPHRAG_DOCKER_URL=` (empty).
4. Run `scripts/check_graphrag.py` (above).

---

## Deployment

Local Docker Compose only (`docker-compose.yml`). The gateway runs in its own compose stack; the two meet on the
external `llm-net` network.

| Service | Ports | Networks | Notes |
|---|---|---|---|
| `redis` | `6379:6379` | default | `redis:7-alpine` with `--appendonly yes`; data in volume `redis_data`; healthcheck `redis-cli ping` |
| `api` | `8001:8000` (8000 belongs to the gateway, 8002 to GraphRAG) | default, `llm-net` | built from `Dockerfile`, runs as a non-root user; reads `.env`; healthcheck `GET /health`; starts after Redis is healthy |
| `frontend` | `127.0.0.1:8502:8501` (this machine only) | default | Streamlit, built from `frontend/`; gets only `API_AUTH_TOKEN` and `API_BASE_URL=http://api:8000`, not the whole `.env`; healthcheck on Streamlit's `/_stcore/health`; starts after the API is healthy |

- `api` and `frontend` restart `unless-stopped`.
- `API_AUTH_TOKEN` is required: compose will not start the frontend without it, and the API will not start if it
  is missing, shorter than 16 characters or a placeholder.
- Only the API joins `llm-net`; Redis and the frontend cannot reach the gateway.

| After | Run |
|---|---|
| editing `.env` | `docker compose up -d --force-recreate api` (a restart does not reload `env_file`) |
| changing code | `docker compose up -d --build` |

---

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest -q                       # offline: fake model, search and pages on fakeredis
$env:REAL_REDIS_URL="redis://localhost:6379/15"               # optional: store tests also on a real Redis (db 15 is wiped)
.\.venv\Scripts\python.exe -m pytest -q
```

275 test functions in 13 files under `tests/`, collected as 606 cases with parametrisation. Last run (2026-12-04):
576 passed, 30 skipped (the real-Redis store tests, skipped when `REAL_REDIS_URL` is unset), in 67 s. No network,
gateway or keys needed.

Scripts against real services:

| Script | Needs | What it does |
|---|---|---|
| `scripts/evaluate.py "question"` | the API running (`--url`, default `http://localhost:8001`) | Starts a run through the API and checks it: report not a code fallback, every `[F-xxx]` maps to a finding, cited pages were fetched, trace has all four agents, caps held, event stream ends cleanly. `--budget KEY=VALUE --expect-partial` tests a budget stop; `--resume RUN_ID` checks a run that was killed and resumed. Exits 0 only if every check passes; appends each run to `data/eval_results.jsonl` |
| `scripts/run_through_gateway.py "question"` | gateway, Redis, Tavily | Runs one question end to end in-process (3 sub-questions by default, `--max-sub-questions`) and prints the result, the gateway's `GET /v1/usage/{run_id}`, and which provider served each agent (from the `X-Gateway-Provider` header) |
| `scripts/check_graphrag.py "question"` | the GraphRAG stack | Checks GraphRAG health and auth (401 means `GRAPHRAG_TOKEN` does not match), then turns one answer into a finding; ends with `[ OK ]` |
| `scripts/try_planner.py "question"` | gateway | Runs only the Planner and prints the plan |

**Outage demo.** `python scripts/e2e_research.py` in the gateway repository runs a research question through this
project with Groq broken halfway. It produced the 48 s / 29 calls / $0.028 result above.

---

## Documentation

### API

All endpoints except `/health` need `Authorization: Bearer <API_AUTH_TOKEN>` and are rate-limited
(`RATE_LIMIT_PER_MINUTE` per caller; over it returns `429` with `Retry-After: 60`). Run ids are `run_` plus 12 hex
characters.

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

curl -N -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab/events
```

### Configuration

From `.env.example`. Budgets are server ceilings; a request can only lower them.

| Variable | Default | Meaning |
|---|---|---|
| `TAVILY_API_KEY` | – | web search |
| `API_AUTH_TOKEN` | – | bearer token for the API; required, 16+ characters |
| `RATE_LIMIT_PER_MINUTE` | 20 | requests per caller per minute |
| `REDIS_URL` | `redis://localhost:6379/0` | compose sets `redis://redis:6379/0` |
| `RUN_TTL_SECONDS` | 86400 | how long run data stays in Redis |
| `MAX_SUB_QUESTIONS` | 5 | sub-questions per plan |
| `MAX_SEARCHES_PER_SUB_QUESTION` | 3 | searches per sub-question |
| `MAX_TOTAL_SEARCHES` | 15 | searches per run |
| `MAX_TOTAL_TOKENS` | 150000 | tokens per run |
| `MAX_COST_USD` | 1.00 | cost cap summed from each call's gateway-reported cost, checked before every call |
| `MAX_DURATION_SECONDS` | 240 | active time per run (downtime is not charged) |
| `MAX_REVISION_ATTEMPTS` | 1 | supervisor revisions per sub-question (0–2) |
| `WRITER_RESERVE_FRACTION` | 0.25 | share of tokens, cost and time kept for the writer (0.05–0.6) |
| `WRITER_RESERVE_SECONDS` | 45 | seconds kept for the writer |
| `RESULTS_PER_SEARCH` | 4 | Tavily results per search |
| `MAX_RESULTS_PER_DOMAIN` | 2 | pages used per domain |
| `MAX_CLAIMS_PER_PAGE` | 3 | claims extracted per page |
| `EXTRACTION_TIMEOUT_SECONDS` | 10 | page fetch timeout |
| `MAX_EXTRACTED_CHARS` | 6000 | page text sent to the model |
| `MAX_DOWNLOAD_BYTES` | 2000000 | page download cap |
| `MAX_PARALLEL_RESEARCH` | 5 | sub-questions researched at the same time; 1 = one by one |
| `GATEWAY_URL` | `http://localhost:8000/v1` | the LLM gateway; required |
| `GATEWAY_KEY` | – | the gateway's `research-assistant` tenant key; required |
| `MAX_RUN_COST_USD` | 0.50 | dollar ceiling per run, checked against the gateway's `/usage/{run_id}` after every agent step |
| `GRAPHRAG_URL` | empty (off) | e.g. `http://127.0.0.1:8002` |
| `GRAPHRAG_TOKEN` | empty | must equal `API_KEY` in GraphRAG's `.env` |
| `LOCK_TTL_SECONDS` | 30 | per-run lock lifetime |
| `SWEEP_INTERVAL_SECONDS` | 15 | how often unfinished runs are picked up |

### Code map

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
| `src/graphrag_client.py` | Optional arxiv-graphrag source: one cited answer becomes one finding |
| `src/store.py` | Redis: run state, snapshots, cache, locks, rate limits, event stream |
| `src/models.py` | Shared Pydantic models (run state, plan, findings, statuses) |
| `src/config.py` | Settings from `.env` and the start-up checks |
| `frontend/` | Streamlit UI (`app.py`) and its server-side API client |
| `scripts/` | Live checks and evaluation (see Testing) |
| `tests/` | Offline pytest suite |
