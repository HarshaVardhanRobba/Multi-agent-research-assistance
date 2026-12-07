# The connected projects

This repo is one of four projects that work as a single system: one retrieves, one researches, one keeps every model
call running, and one measures answer quality.

[← Back to README](../Readme.md)

```
                       ┌─────────────────────────────────────┐
                       │   Self-Healing LLM Gateway          │
                       │   NVIDIA NIM · OpenAI · Gemini      │
                       │   breakers, failover, cost per call │
                       └──────────▲───────────────▲──────────┘
                    every LLM call│               │every LLM call
                                  │               │
 ┌────────────────────────────────┴──┐   POST   ┌─┴─────────────────────────────┐
 │ Multi-Agent Research Assistant    │  /ask    │ Graph RAG                     │
 │ (this repo)                       ├─────────►│ arXiv papers in Neo4j +       │
 │ live web research, cited reports  │ optional │ pgvector, cited answers       │
 └───────────────────────────────────┘ 2nd      └──────────────┬────────────────┘
                                       source                  │ exported answers
                                                               ▼
                                                ┌───────────────────────────────┐
                                                │ LLM-as-judge (in progress)    │
                                                │ rubric scoring, human         │
                                                │ calibration in Postgres       │
                                                └───────────────────────────────┘
```

| Project | Job | State | Repo |
|---|---|---|---|
| **Graph RAG** | Answers questions about arXiv papers with a knowledge graph plus vector search | working | [Graph-Rag](https://github.com/HarshaVardhanRobba/Graph-Rag) |
| **Multi-Agent Research Assistant** | Researches any question on the live web and returns a cited report | working | this repo |
| **Self-Healing LLM Gateway** | Keeps model calls running through provider outages and attributes their cost | working | [Self-healing-LLM-gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) |
| **LLM-as-judge** | Scores answers against a rubric, calibrated against human labels | in progress | [LLM-as-judge](https://github.com/HarshaVardhanRobba/LLM-as-judge) |

## Self-Healing LLM Gateway

An OpenAI-compatible gateway in front of three providers (NVIDIA NIM, OpenAI and Gemini, through LiteLLM). It trips a
circuit breaker per provider when one degrades, reroutes traffic, checks for recovery with half-open probes, hedges
slow `fast`-class calls, queues deferrable work with idempotency keys, and records the cost of every call by tenant
and feature (Prometheus and Grafana).

**How this repo uses it.** Every model call goes through it. Agents name a request class (`smart` for planner and
writer, `fast` for researcher and supervisor) and send their role as `X-Feature` and the run id as `X-Run-Id`. The
run's dollar ceiling is read back from the gateway's `GET /v1/usage/{run_id}` after every agent step.

**Measured in the gateway repo** (10-minute load test at 0.4 req/s, first-choice provider forced to 100% errors for 3
minutes):

| | Single provider | Self-healing gateway |
|---|---|---|
| Availability during the outage | 0% | **100%** |
| Overall availability | 69.6% | **100%** |

With the first-choice provider (Groq at the time) broken mid-run, a research run from this repo still completed in
48 s: 29 gateway calls, 28 served by OpenAI after failover, $0.028.

## Graph RAG

Question answering over arXiv papers. An LLM extracts entities and relations from paper chunks into Neo4j, and the
same chunks are embedded in Postgres with pgvector. At query time a router picks vector search, graph search or both,
and the answer cites its source chunks with a citation check. Its chat calls also go through the gateway.

**How this repo uses it.** An optional second evidence source: on research pass 1 the Researcher sends each
sub-question to Graph RAG's `POST /ask`, and a cited answer becomes one finding linked to the arXiv paper. See
[ARCHITECTURE.md](ARCHITECTURE.md#the-graphrag-connection).

**Measured in the Graph RAG repo:** with every provider broken for 90 s at the start of an ingest, all 5 extraction
jobs queued and drained after recovery, and re-running the same ingest changed no node counts (0 duplicate nodes).
Answer-quality numbers are not measured yet. 146 unit and API tests.

## LLM-as-judge

A judge model that scores Graph RAG answers against a written rubric, and a Postgres database for calibrating that
judge against human labels.

**Done so far:**

- a rubric with four criteria scored 1–3: faithfulness, relevance, completeness and safety (safety may never drop)
- judge prompts `judge_v1` and `judge_v2`, each with a score-first control variant, to measure whether reasoning
  before scoring changes the result
- Pydantic output schemas, an immutable prompt registry and a Postgres schema for items, human labels, judge runs,
  pairwise bias checks and CI evaluations
- `judge()`, which scores one item with a registered prompt, and a smoke run on 5 sample rows exported from Graph RAG

**Not built yet:** a batch runner that writes to the database, the labeling flow, the agreement analysis (kappa) and
the bias measurements (position, length, self-preference).

**How this repo connects.** Not connected yet. Report quality here is checked only by automated citation checks
(see [RESULTS.md](RESULTS.md#not-measured)).
