# Multi-Agent Research Assistant

> A production-grade multi-agent system that takes a research question and returns a fully cited report in under five minutes — with durable run state, per-run cost caps, and a step-level trace for every execution.

---

## Result

Measured on 2026-11-30 with `gpt-4o-mini` for every role, Tavily search, and the default budgets
(150k tokens, 15 searches, $1.00, 240 s). Each run was checked by `scripts/evaluate.py`: report not a
code fallback, every `[F-xxx]` maps to a validated finding, every cited web page was actually fetched,
trace has planner, researcher, supervisor and writer steps, caps respected, event stream ends cleanly.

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

| Property | How it holds | Evidence |
|---|---|---|
| Citation validity | Unknown citation ids are stripped in code and listed in the report's verification notes | offline tests + every live run above |
| Run durability | State, snapshot and active-run set commit to Redis in one transaction per step; a restarted worker resumes from the last committed step | offline crash-and-resume tests; one live run killed by a container rebuild resumed as attempt 2 without re-planning. The guide's formal kill test (Part 12.2) was not run |
| Cost enforcement | Token, search, time and dollar caps checked in graph code before every search and model call, with a reserve kept for the writer | offline budget tests |
| Debuggability | Every step's input, output, tool calls, tokens, cost and latency via `GET /research/{id}/trace` | every live run above |

Not measured: p95 latency (too few runs), behaviour under concurrent users, and quality of the reports beyond the
automated citation checks.

**Demo:** [90-second walkthrough — question in, cited report out, trace inspection](#)

---

## Overview

Most agent demos are fragile. They work once, on one machine, with one question, in the right mood. They have no memory of where they were if the process dies. They have no ceiling on what they spend. And when they return a bad answer, there is no way to find out why.

This project is built around the three properties that separate a production agent from a tutorial agent: **durable state**, **enforced budgets**, and **step-level tracing**.

The system accepts a research question via a REST API, decomposes it into sub-questions using a Planner agent, sends each sub-question to a Researcher agent backed by live web search, and assembles the results into a fully cited report via a Writer agent. A Supervisor agent orchestrates the entire loop, enforces budgets at the graph level, and decides when the work is done.

Every run is persisted to Redis after each node. A crashed or redeployed process picks up from the last completed step. Every claim in the final report is validated against a real finding record before the response is returned. Every run exposes a trace endpoint showing exactly what each agent received, produced, and spent.

---

## Problem Statement

### What existing approaches get wrong

The standard approach to multi-agent research systems has four failure modes that appear in almost every implementation.

**Agents defined by personality, not by schema.** Prompts like "you are a world-class researcher" produce unpredictable hand-offs. When the downstream agent receives output in the wrong shape, the system fails silently or produces hallucinated citations. The fix is to define every agent as a prompt plus a typed output schema using Pydantic models, so hand-offs are machine-checkable, not human-interpreted.

**No budget enforcement.** A single uncapped run can cost more than the entire project budget. Telling the model to "be efficient" in a prompt is not a budget. The fix is to enforce ceilings in the graph itself — maximum sub-questions, maximum searches per sub-question, maximum total tokens, and a wall-clock ceiling — so the system stops spending regardless of what the model wants to do next.

**Search failures treated as exceptions.** When a search times out, hits a paywall, or gets rate-limited, most implementations throw an exception that kills the run. The fix is to model every failure path as a typed state object the supervisor can inspect and route around, so the system degrades gracefully instead of crashing.

**No trace.** When an agent returns a bad answer, there is no way to find out which step produced it, what inputs that step received, or how many tokens it consumed. The fix is to log every node transition — agent, input, output, tools called, tokens, latency — and expose it via an API endpoint. This is the single property that makes the system debuggable in production and defensible in an interview.

### What this system does differently

This system treats each of the four failure modes as a first-class engineering requirement with a test written before the code.

Agents are typed schemas. The Planner, Researcher, and Writer each have a Pydantic model defining the exact shape of their output. The Supervisor validates that shape after every node transition before routing to the next step.

Budgets are graph code. Sub-question count, per-question search count, total token ceiling, and wall-clock ceiling are all implemented as counter objects attached to the LangGraph shared state. They are checked at every edge. A prompt cannot override them.

Search failures are states. The Live Search System returns one of four typed states on failure — NoResults, RateLimited, Paywalled, TimedOut — each of which the Supervisor can act on. None of them raise an exception.

Every run has a trace. The Tracing System records agent name, input payload, output payload, tool calls, token count, and latency for every node in every run. It is stored in Redis alongside the run state and returned by `GET /research/{id}/trace`.

---

## How It Differs from Standard Approaches

### vs. a single LLM call with a search tool

A single model call with search appended is not a research system. It is a single-turn completion with retrieval. It cannot decompose a complex question into parallel sub-questions, it cannot enforce a spending limit, it cannot resume from a failure, and it cannot explain what it did.

This system uses a structured multi-agent graph where each agent has a single responsibility and a typed contract. The Supervisor checks outputs between agents rather than trusting a single model to self-regulate.

### vs. a standard LangChain agent with tools

LangChain agents with tool use are powerful for single-hop tasks. They become unreliable at multi-step research because there is no external structure enforcing completion quality. The model decides when it is done, which is not a reliable signal.

This system uses LangGraph to make the control flow explicit. Nodes are agents. Edges are supervisor routing decisions. Budgets are counters in the shared state object, not instructions in a prompt. The model never decides when the run is done — the graph does.

### vs. AutoGPT-style autonomous agents

Autonomous agents run without a human-defined stopping condition. They accumulate cost and context until they either succeed or exceed a limit they set for themselves. They have no concept of "the plan is complete" separate from "the model thinks the plan is complete."

This system uses a Planner-generated plan as the ground truth for completion. The Supervisor compares the accumulated findings against the original plan after every Researcher pass. The revision loop is capped at one resend. The run ends when the plan is covered or a budget is hit — whichever comes first.

### vs. a RAG pipeline

A RAG pipeline retrieves from a fixed corpus and answers in one step. It cannot issue live searches, cannot decompose a question, cannot track provenance across multiple sources over multiple turns, and cannot enforce spending.

This project's Researcher agent issues live search via Tavily, fetches and extracts the full page content rather than trusting search snippets, tracks every finding as a record with claim, source URL, snippet, and timestamp, and passes only validated findings to the Writer.

---

## System Architecture

```
+-------------------+      POST /research  (202 + run_id)      +-----------------------------+
|                   | ---------------------------------------> |        FastAPI Layer        |
|    API Client     |      GET  /research/{id}                 |  - Bearer token auth        |
| (curl, evaluate.py| <--------------------------------------- |    (secrets.compare_digest) |
|  scripts, UI)     |      GET  /research/{id}/trace           |  - Rate limit (Redis count) |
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
|  commit state + snapshot in ONE Redis transaction -> emit event                               |
|                                                                                               |
|  BudgetService (budget.py): token / search / time / $ caps checked in code before every       |
|  search and model call; a reserve is kept for the Writer; downtime is never charged.          |
+-------+-----------------------+-------------------------+-------------------------+-----------+
        |                       |                         |                         |
        | persist after         | structured calls        | search + fetch          | 2nd source
        | EVERY node            | (forced function call,  | (Researcher only)       | (Researcher,
        |                       |  Pydantic-validated)    |                         |  pass 1)
        v                       v                         v                         v
+---------------------+ +----------------------+ +-------------------------+ +------------------------+
|  Redis 7 (AOF on)   | |  OpenAI API (llm.py) | |  Tavily Search API      | | arxiv-graphrag service |
| - Run state JSON    | | - Planner: Plan      | |  (search.py, in thread) | | (graphrag_client.py)   |
| - Step snapshots    | | - Extract: ClaimsOut | |           |             | | POST /ask + X-API-Key  |
| - Active-runs set   | | - Supervisor:        | |           v             | |   |                    |
| - Per-run cache     | |     DecisionOut      | |  Web pages (extract.py) | |   v                    |
|   (search, pages)   | | - Writer: ReportDraft| | - SSRF guard, re-checked| | FastAPI :8000          |
| - Run locks         | | - 1 repair retry,    | |   on every redirect hop | |  +- Neo4j (graph)      |
| - Rate-limit counts | |   tenacity retries   | | - httpx, size cap       | |  +- Postgres/pgvector  |
| - Event list +      | | - tokens charged to  | | - trafilatura text      | | cited arXiv passage -> |
|   Pub/Sub channel   | |   the run budget     | | - quotes verified       | |   one finding          |
+---------------------+ +----------------------+ +-------------------------+ +------------------------+
```

How a run flows:
1. `POST /research` stores a queued run in Redis, emits `run_queued` and schedules it; the client gets a run id at once.
2. The Planner turns the question into up to 5 sub-questions with search queries.
3. Select picks every open sub-question; one Researcher per sub-question runs at the same time. Each one
   searches Tavily, fetches pages through the SSRF guard, asks OpenAI for claims with exact quotes, and keeps
   a claim only if its quote is really on the page. On pass 1 it can also ask the GraphRAG service.
4. The Supervisor approves, skips, or asks for one revision with new queries; code decides alone when the
   revision limit, searches or budget are used up.
5. The Writer sees only the finding registry. Code strips any citation to an unknown finding, adds known
   limitations, and falls back to a report built from the findings if the writer fails.
6. Every step is committed to Redis with a snapshot, so a killed worker's run is picked up by the sweeper
   and continues from the last finished step. Events stream to the client over SSE.

## How This Project and the GraphRAG Project Work Together

Two separate projects, two separate jobs. This project answers **open questions from the live web**. The
arxiv-graphrag project answers **questions about a fixed set of arXiv papers** it has already read and
stored as a knowledge graph. This project can call it as a second, optional evidence source.

| | Multi-Agent Research Assistant (this project) | arxiv-graphrag (separate project) |
|---|---|---|
| Purpose | Research any question and return a fully cited report | Answer questions about a curated arXiv paper collection |
| Knowledge source | The live web, found through Tavily at question time | arXiv papers ingested ahead of time (default topic: retrieval-augmented generation) |
| How it finds evidence | Search, fetch pages, extract claims with exact quotes | Vector search over paper chunks (Postgres + pgvector) and graph search over extracted entities and relations (Neo4j) |
| Output | A multi-section report; every claim cites a finding `[F-001]` that links to a fetched page | One answer citing paper chunk ids, with a citation check |
| Freshness | As fresh as the web today | Only as fresh as the last ingest |
| Strength | Breadth: any topic, many sources | Depth: connections between papers, methods and concepts |
| Runs as | API on port 8001 (Docker), Redis | API on port 8000, UI on 8501, Neo4j, Postgres (Docker) |

Combined, a report gets web breadth plus paper-level evidence when the question touches the papers GraphRAG holds.

### Where GraphRAG is called

GraphRAG is used **only by the Researcher**, **only on research pass 1** of each sub-question (not on revisions),
**once per sub-question**, after the web research for that sub-question has finished, and only when `GRAPHRAG_URL`
is set. Planner, Supervisor and Writer never call it.

```
 Question
    |
    v
 [1 Planner] --------- OpenAI ---------> 2-5 sub-questions, each with 1-3 search queries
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
    |                          --> OpenAI extract: up to 3 claims, each with an exact quote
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
 [4 Supervisor] ------ OpenAI ---------> approve / skip / revise once (revision = web path only)
    |
    v  (loop back to Select until every sub-question is closed or a budget runs out)
 [5 Writer] ---------- OpenAI ---------> report that cites findings, e.g. "... [F-007]"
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

A GraphRAG finding is treated like any other: the Supervisor sees it when judging coverage, the Writer may cite
it, and the reference list labels it `(graphrag)`. Web findings must pass the exact-quote check against the page
this project fetched; GraphRAG findings rely on GraphRAG's own citation check instead, because the passage comes
from GraphRAG's store, not from a page this project downloaded.

### When GraphRAG is off or fails

- `GRAPHRAG_URL` empty: step 3b is skipped. Everything else works the same.
- GraphRAG down, slow (30 s timeout), wrong key (401), or no usable cited answer: the Researcher records a
  `graphrag` tool call in the trace with the outcome and carries on. A run never fails because of GraphRAG.
- Inside Docker, `127.0.0.1` is the container itself, so `docker-compose.yml` points the API at
  `http://host.docker.internal:8000`. Set `GRAPHRAG_DOCKER_URL=` (empty) in `.env` to turn it off there.

### Setting it up

1. Start the GraphRAG stack in its own folder: `docker compose up -d` (backend on 8000, UI on 8501).
2. Optional but recommended: put the same random value in GraphRAG's `.env` as `API_KEY=` and in this project's
   `.env` as `GRAPHRAG_TOKEN=`, then recreate GraphRAG's containers:
   `docker compose up -d --force-recreate backend frontend` (a plain restart does not reload `.env`).
3. In this project's `.env`: `GRAPHRAG_URL=http://127.0.0.1:8000`.
4. Check the link: `.\.venv\Scripts\python.exe scripts/check_graphrag.py "How does DuetRAG improve retrieval-augmented generation?"`
   It must end with `[ OK ]`.

---

## Stack

| Layer | Technology |
|---|---|
| Agent orchestration | LangGraph |
| LLM inference | OpenAI API (`gpt-4o-mini` in the measurements; one model per role is configurable) |
| Live search | Tavily |
| Page extraction | httpx + trafilatura, with an SSRF guard re-checked on every redirect |
| Optional second source | arxiv-graphrag service over HTTP |
| Run state persistence | Redis |
| API | FastAPI + server-sent events |
| Schema validation | Pydantic |

---

## Key Design Decisions

**Budgets live in graph code, not in prompts.** Every budget — sub-question count, searches per question, total tokens, wall clock — is a counter object in the LangGraph shared state checked at every routing edge. A prompt instruction to "be efficient" is not a budget and cannot be enforced. This decision makes cost behavior deterministic and testable.

**Agents are schemas, not personalities.** Every agent is defined by a prompt, a tool set, and a typed Pydantic output schema. There are no personality descriptions. This makes every hand-off machine-checkable and makes failures specific enough to debug.

**Search failures are typed states, not exceptions.** The Live Search System returns `NoResults`, `RateLimited`, `Paywalled`, or `TimedOut` — each a typed object the Supervisor can route around. This means a single failed search does not kill the run.

**Revision is capped at one.** The Supervisor can send a Researcher pass back for revision exactly once per sub-question. Unlimited revision loops are how a single run costs twelve dollars. This cap is encoded in the graph, not communicated to the model.

---

## What Did Not Work

**Using model judgment to cap revisions.** The first implementation asked the Supervisor to decide whether another revision was "worth it." The model almost always said yes. The fix was to hardcode the cap to one revision in the graph and remove the decision from the model entirely.

**Trusting search snippets.** The first Researcher implementation passed search snippets directly to the Writer. Snippets are truncated and often misleading. The fix was to fetch and extract the full page content and use that as the finding body. This increased latency per finding by roughly 800ms and was worth every millisecond.

**Letting the writer validate its own citations.** The first Writer prompt asked the model to only cite sources it had received. It cited sources it had not received. The fix was to extract every citation marker from the report and validate it against the finding store in deterministic code before the response was returned, regenerating if any marker failed to resolve.

---

## Resume Line

Built a multi-agent research system (LangGraph, OpenAI API, Tavily) with supervisor and worker topology, durable run state in Redis that resumes after a process kill, per-run token, search and time caps, and step-level tracing exposed through an API [median 68 s and $0.012 per fully cited report; 8/8 evaluation runs passed every citation and trace check; parallel research cut median latency 2.5x].

---

## Setup

```powershell
cp .env.example .env                      # add OpenAI and Tavily keys, a 16+ character API_AUTH_TOKEN, model names
python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts/check_openai.py gpt-4o-mini   # must print [ OK ]
docker compose up -d --build              # Redis, the API on :8001 and the web UI on :8502
```

Open **http://localhost:8502**, type a question and press *Start research*. The page shows each step live,
then the cited report (downloadable as Markdown), the sub-questions with the supervisor's decisions, every
finding with its quote, every source with its fetch status, and the step-by-step trace. The UI calls the API
server-side, so the token stays out of the browser; it listens on this machine only (127.0.0.1).

The same API can be used directly:

```bash
curl -X POST http://localhost:8001/research \
  -H "Authorization: Bearer $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"question": "How do LangGraph checkpointers persist agent state?", "budget_overrides": {"max_total_tokens": 40000}}'
# returns 202: {"run_id": "run_0123456789ab", "status": "queued", "links": {...}}

curl -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab
# status, per-sub-question results, budget use, and the cited report when complete

curl -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab/trace
# every step: agent, input, output, tool calls, tokens, cost, latency

curl -N -H "Authorization: Bearer $API_AUTH_TOKEN" http://localhost:8001/research/run_0123456789ab/events
# live server-sent events, ending with report_completed or run_failed
```

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q                       # offline: fake model, search and pages on fakeredis
$env:REAL_REDIS_URL="redis://localhost:6379/15"               # optional: store tests also on a real Redis (db 15 is wiped)
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/evaluate.py "Your question"  # live end-to-end check against the running API
```