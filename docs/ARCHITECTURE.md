# Architecture

How a question becomes a cited report, how model calls reach a provider, and the design decisions behind it.

[← Back to README](../Readme.md)

## System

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

## How a run flows

1. `POST /research` stores a queued run in Redis, emits `run_queued` and schedules it; the client gets a run id at once.
2. The Planner turns the question into up to 5 sub-questions with search queries.
3. Select picks every open sub-question; one Researcher per sub-question runs at the same time. Each one searches
   Tavily, fetches pages through the SSRF guard, asks the model for claims with exact quotes, and keeps a claim only
   if its quote is really on the page. On pass 1 it can also ask the GraphRAG service.
4. The Supervisor approves, skips, or asks for one revision with new queries. Code decides alone when the revision
   limit, searches or budget are used up.
5. The Writer sees only the finding registry. Code strips any citation to an unknown finding, adds known
   limitations, and falls back to a report built from the findings if the writer fails.
6. Every step is committed to Redis with a snapshot, so a killed worker's run is picked up by the sweeper and
   continues from the last finished step. Events stream to the client over SSE.

## How model calls reach a provider

Agents name a **request class**, never a model. The
[gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) maps the class to a real provider and
model, retries, and fails over when a provider breaks. No provider key lives in this project.

| Agent | Request class | `X-Feature` |
|---|---|---|
| Planner | `smart` | `planner` |
| Researcher (claim extraction) | `fast` | `researcher` |
| Supervisor | `fast` | `supervisor` |
| Writer | `smart` | `writer` |

- Every call also sends `X-Run-Id: <run_id>` and a fresh `X-Request-Id`.
- After every agent step the graph calls the gateway's `GET /v1/usage/{run_id}`. Once the reported cost reaches
  `MAX_RUN_COST_USD`, research stops like any other budget; if the writer step pushed it over, the run ends as
  `budget_exceeded`. If the usage call fails, the run carries on and the token caps still apply.
- A gateway `503` (every provider degraded) is waited out once, using `Retry-After` capped at 30 s.
- A `400` is logged with its request id as a client bug.

## The GraphRAG connection

[Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) answers questions about a fixed set of arXiv papers it
stored as a knowledge graph. This project can call it as a second, optional evidence source.

| | Multi-Agent Research Assistant | Graph RAG |
|---|---|---|
| Purpose | Research any question and return a fully cited report | Answer questions about a curated arXiv paper collection |
| Knowledge source | The live web, found through Tavily at question time | arXiv papers ingested ahead of time (default topic: retrieval-augmented generation) |
| How it finds evidence | Search, fetch pages, extract claims with exact quotes | Vector search (Postgres + pgvector) and graph search over extracted entities and relations (Neo4j) |
| Output | A multi-section report; every claim cites a finding `[F-001]` that links to a fetched page | One answer citing paper chunk ids, with a citation check |
| Freshness | As fresh as the web today | Only as fresh as the last ingest |
| Strength | Breadth: any topic, many sources | Depth: connections between papers, methods and concepts |
| Runs as | API on port 8001, UI on 8502, Redis (Docker) | API on port 8002, UI on 8501, Neo4j, Postgres (Docker) |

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
    |       Graph RAG: route the question -> vector search (pgvector) and/or graph search (Neo4j)
    |                  -> generate an answer citing paper chunks -> check its own citations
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

| GraphRAG `/ask` response field | Used as |
|---|---|
| `answer` (first sentence, citation markers removed) | the finding's `claim` |
| `citations` -> first cited entry in `passages` | which paper passage backs the claim |
| passage `text` (title, author and date lines removed) | the finding's `snippet` (the quote) |
| passage `doc_id` | `source_url` = `https://arxiv.org/abs/<doc_id>` |
| `Title:` line of the passage | `source_title` |
| `citations_ok` false, or `redirected` true | rejected: no finding is added |

A GraphRAG finding is treated like any other: the Supervisor sees it, the Writer may cite it, and the reference list
labels it `(graphrag)`. Web findings must pass the exact-quote check against the page this project fetched; GraphRAG
findings rely on GraphRAG's own citation check, because the passage comes from GraphRAG's store.

When GraphRAG is off or fails:

- `GRAPHRAG_URL` empty: step 3b is skipped. Everything else works the same.
- GraphRAG down, slow (30 s timeout), wrong key (401), or no usable cited answer: the Researcher records a
  `graphrag` tool call in the trace with the outcome and carries on. A run never fails because of GraphRAG.

## Key design decisions

**Budgets live in graph code, not in prompts.** Sub-questions, searches, tokens, active time and cost are checked in
code before every search and model call; the gateway's dollar figure is checked after every step. A prompt
instruction to "be efficient" is not a budget.

**Agents are schemas, not personalities.** Every agent is a prompt, a tool set and a typed Pydantic output schema,
called through a forced function call. Every hand-off is machine-checkable.

**Search failures are typed states, not exceptions.** Search and fetch return a status (`no_results`,
`rate_limited`, `paywalled`, `timeout`, `blocked`, ...) the Supervisor can route around.

**Revision is capped at one.** The Supervisor can send a sub-question back once. The cap is in the graph, not in the
prompt.

**Agents name a request class, not a model.** Provider choice, retries and failover belong to the gateway. This
project sets `max_retries=0` so the two layers never retry on top of each other, and takes each call's cost from the
gateway (`X-Gateway-Cost-USD`) and the run's total from `/v1/usage/{run_id}`.

## What did not work

**Using model judgment to cap revisions.** The first Supervisor decided whether another revision was "worth it." It
almost always said yes. The fix was a hard cap of one revision in the graph.

**Trusting search snippets.** The first Researcher passed search snippets straight to the Writer. Snippets are
truncated and often misleading. The fix was to fetch and extract the full page. This added roughly 800 ms per finding
and was worth it.

**Letting the writer validate its own citations.** The first Writer prompt asked the model to cite only sources it
had received. It cited sources it had not received. The fix was to check every citation marker against the finding
store in code before the report is returned.

## Stack

| Layer | Technology |
|---|---|
| Agent orchestration | LangGraph |
| LLM calls | `langchain-openai` `ChatOpenAI` pointed at the self-healing LLM gateway (OpenAI-compatible), request classes `fast` / `smart` |
| Live search | Tavily |
| Page extraction | httpx + trafilatura, with an SSRF guard re-checked on every redirect |
| Optional second source | Graph RAG service over HTTP |
| Run state persistence | Redis 7 (AOF) |
| API | FastAPI + server-sent events |
| UI | Streamlit |
| Schema validation | Pydantic |
