# Multi-Agent Research Assistant

> A production-grade multi-agent system that takes a research question and returns a fully cited report in under five minutes — with durable run state, per-run cost caps, and a step-level trace for every execution.

---

## Result

| Metric | Value |
|---|---|
| End-to-end report latency (p95) | < 5 minutes |
| Citation validation rate | 100% (unresolved citations trigger regeneration) |
| Run durability | Process kill and resume with zero replay from start |
| Cost enforcement | Hard ceiling per run enforced in graph code, not prompts |
| Debuggability | Full step-level trace available for every run via API |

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

## Architecture

```
Research Question
        │
        ▼
   Planner Agent  ──────────────────────────────────────────────────────────────────┐
   (sub-question plan)                                                               │
        │                                                                            │
        ▼                                                                            │
  Supervisor  ◄──────────────────── LangGraph Shared State ──────────────────────►  │
  (routes, reviews, enforces budgets)                                               │
        │                                                                            │
        ▼                                                                            │
 Researcher Agent                                                                    │
 (live search → page fetch → content extract → finding record)                      │
        │                                                                            │
        ▼                                                                            │
  Supervisor  (plan covered? sources sufficient? budget remaining?)                  │
        │                                    │                                       │
     yes ▼                               no, revise ──────────────────► one resend ─┘
        │
        ▼
  Writer Agent
  (findings → report with citation markers)
        │
        ▼
  Citation Validator
  (every marker resolved against finding record — reject and regenerate if not)
        │
        ▼
  Redis  ◄──── Run State written after every node (run id, plan, findings, tokens)
        │
        ▼
  FastAPI  →  POST /research  →  run id
             GET  /research/{id}  →  status + report
             GET  /research/{id}/trace  →  full step log
```

---

## Stack

| Layer | Technology |
|---|---|
| Agent orchestration | LangGraph |
| LLM inference | Claude API (claude-sonnet-4-6) |
| Live search | Tavily |
| Run state persistence | Redis |
| API | FastAPI |
| Schema validation | Pydantic |
| Monitoring | Prometheus + Grafana |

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

Built a multi-agent research system with Planner / Researcher / Writer / Supervisor topology over LangGraph; enforced hard per-run cost caps in graph code; persisted durable run state in Redis so crashed processes resume without replay; exposed step-level traces for every run via API endpoint.

---

## Setup

```bash
git clone https://github.com/your-org/multi-agent-research-assistant
cd multi-agent-research-assistant
cp .env.example .env          # add Claude API key, Tavily key, Redis credentials
make install
make up                       # starts Redis and FastAPI via docker-compose
```

```bash
curl -X POST http://localhost:8000/research \
  -H "Content-Type: application/json" \
  -d '{"question": "What are the main scaling bottlenecks in transformer inference?"}'

# returns: {"run_id": "run_abc123"}

curl http://localhost:8000/research/run_abc123
# returns: status + fully cited report when complete

curl http://localhost:8000/research/run_abc123/trace
# returns: full step-by-step log of every agent, input, output, tokens, latency
```

---

## Running Tests

```bash
make test-unit          # isolated agent schema tests, budget enforcement tests
make test-integration   # state graph transitions, Redis persistence, search failure paths
make test-e2e           # full pipeline from question to cited report
make test-chaos         # kill-and-resume test against a live run
```