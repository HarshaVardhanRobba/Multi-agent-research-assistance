<div align="center">

<h1>Multi-Agent Research Assistant</h1>

<p><strong>Ask a research question. Get a fully cited report in about a minute.</strong></p>

<p>Every claim is checked against its source, every run can be traced step by step, and no run can overspend.</p>

<p>
   <a href="#overview">Overview</a> ·
  <a href="#the-problem">Problem</a> ·
  <a href="#how-it-solves-it">Solution</a> ·
  <a href="#before-and-after">Before and after</a> ·
  <a href="#setup-info">Setup</a> ·
  <a href="#learn-more">Docs</a>
</p>

<p>
  <a href="docs/RESULTS.md"><strong>Results</strong></a> ·
  <a href="docs/ARCHITECTURE.md"><strong>Architecture</strong></a> ·
  <a href="docs/SETUP.md"><strong>Setup</strong></a> ·
  <a href="docs/API.md"><strong>API</strong></a> ·
  <a href="docs/TESTING.md"><strong>Testing</strong></a> ·
  <a href="docs/ECOSYSTEM.md"><strong>Connected projects</strong></a>
</p>

<p>
  <img alt="Python 3.13" src="https://img.shields.io/badge/Python-3.13-3776AB"/>
  <img alt="LangGraph" src="https://img.shields.io/badge/LangGraph-agents-1C3C3C"/>
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-API-009688"/>
  <img alt="Redis" src="https://img.shields.io/badge/Redis-state-DC382D"/>
  <img alt="Docker Compose" src="https://img.shields.io/badge/Docker-Compose-2496ED"/>
  <img alt="Tests" src="https://img.shields.io/badge/tests-576%20passed-34D058"/>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue"/></a>
</p>

</div>

> **In one line:** a planner splits your question into sub-questions, researchers search the live web for each one
> at the same time, a supervisor checks their work, and a writer turns the checked evidence into a cited report.

> **Demo video coming soon:** a 90-second walkthrough from question to cited report, then the trace.

<!-- [![90-second demo](docs/screenshots/demo-thumbnail.png)](https://www.youtube.com/watch?v=VIDEO_ID) -->

---

## Overview

**Multi-Agent Research Assistant** takes a question, splits it into sub-questions, researches each one on the live
web at the same time, and writes a report where every claim cites a finding that was checked against the page it
came from.

It is built around the three things most agent demos lack:

| What | Why it matters |
|---|---|
| **Durable state** | every step is saved to Redis, so a crashed run continues instead of starting over |
| **Budgets enforced in code** | searches, tokens, time and dollars are capped by the program, not by asking the model nicely |
| **A step-by-step trace** | for every run you can see what each agent received, produced, called and spent |

Every model call goes through a
[self-healing LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway), so a run keeps going
when a model provider goes down.

### Highlights

<table>
  <tr>
    <td width="50%"><strong>Fast</strong><br />Median <strong>67.8 s</strong> from question to cited report, 2.5x faster than researching sub-questions one by one.</td>
    <td width="50%"><strong>Cheap and capped</strong><br />Median <strong>$0.012</strong> per report. Token, search, time and dollar caps are checked in code, never in prompts.</td>
  </tr>
  <tr>
    <td><strong>Cited and checked</strong><br />A claim is kept only if its quote is really on the fetched page. Citations to unknown findings are removed in code: 0 left in 8 of 8 evaluated runs.</td>
    <td><strong>Durable</strong><br />Every step is committed to Redis, so a killed worker's run resumes from the last finished step.</td>
  </tr>
  <tr>
    <td><strong>Traceable</strong><br /><code>GET /research/{id}/trace</code> shows what each agent received, produced, called and spent.</td>
    <td><strong>Outage-proof</strong><br />With the main AI provider broken mid-run, a run still finished in <strong>48 s</strong>: 28 of 29 calls were served by a backup provider.</td>
  </tr>
  <tr>
    <td><strong>Connected</strong><br />Can pull cited evidence from arXiv papers through <a href="https://github.com/HarshaVardhanRobba/Graph-Rag">Graph RAG</a> as a second source.</td>
    <td><strong>Usable</strong><br />A Streamlit web UI shows each step live, then the report, findings, sources and trace.</td>
  </tr>
</table>

---

## The problem

Ask a single AI call to research a question and you get an answer with no reliable sources. Wrap it in an agent loop
and new problems appear:

| Problem | What actually happens |
|---|---|
| **Invented citations** | Told to cite only the sources it received, the writer model still cited sources it had never seen. |
| **Runaway cost** | The model decides when it is done. Asked whether another revision was "worth it", it almost always said yes. |
| **Lost work** | If the process dies mid-run, the run starts over or is lost. |
| **No way to debug** | When the answer is wrong, nothing shows which step went wrong or what it was given. |
| **One point of failure** | When the AI provider has an outage, every run fails with it. |

> **Image coming soon:** a typical agent run going wrong.

<!-- ![The problem](docs/screenshots/problem.png) -->

---

## How it solves it

Four agents work together on a LangGraph state machine. Each one returns a typed Pydantic schema, so every hand-off
between them can be checked by code.

```mermaid
flowchart LR
    Q[Question] --> P[Planner]
    P --> R1[Researcher 1]
    P --> R2[Researcher 2]
    P --> R3[Researcher N]
    R1 & R2 & R3 --> S[Supervisor]
    S -- revise once --> R1
    S -- approved --> W[Writer]
    W --> C[Citation check in code]
    C --> Rep[Cited report]
```

| Step | Agent | What it does |
|---|---|---|
| 1 | **Planner** | Splits the question into up to 5 sub-questions, each with search queries. |
| 2 | **Researchers** | One per sub-question, all at once. Search with Tavily, read the full page, keep a claim only if its exact quote is on the page. |
| 3 | **Supervisor** | Approves, skips, or sends a sub-question back for one more try. |
| 4 | **Writer** | Writes the report from the saved findings only. Code then removes any citation that does not match a real finding. |

And the safeguards around them, one for each problem above:

| Problem | How this project solves it |
|---|---|
| Invented citations | **Evidence before prose.** Pages are fetched in full through an SSRF guard, quotes are verified on the page, and every citation is checked in code before the report is returned. |
| Runaway cost | **Budgets in code.** Sub-questions, searches, tokens, active time and dollars are checked before every search and model call, with a reserve so the writer always runs. Revisions are capped at one by the graph. |
| Lost work | **State in Redis after every step.** State and a snapshot are committed in one transaction, with a lock per run. A sweeper continues runs whose worker died. |
| No way to debug | **A trace for every run.** Input, output, tool calls, tokens, cost and latency per step, served by the API and shown in the UI. Failed searches and paywalled pages become statuses, not crashes. |
| One point of failure | **A gateway in front of the models.** Agents ask for a request class (`smart` or `fast`), never a model. The gateway picks the provider, fails over when one breaks, and reports each run's real cost back. |

> **Image coming soon:** the agent flow with Redis, the gateway and Graph RAG around it.

<!-- ![How it works](docs/screenshots/how-it-works.png) -->

Full diagrams, design decisions and what did not work: [ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## Before and after

| | Before | After |
|---|---|---|
| Time to a cited report | 169.9 s median, sub-questions one at a time | **67.8 s** median, sub-questions in parallel |
| Citations to sources the writer never received | the first writer produced them | **0** left in any evaluated report |
| Revisions | the model kept asking for more | capped at **1** per sub-question, in the graph |
| Search results | truncated snippets passed to the writer | full page fetched, quotes verified on the page |
| Main AI provider down | a single provider gave **0%** availability during a forced outage (gateway benchmark) | research run **finished in 48 s**, 28 of 29 calls failed over |
| Cost of a run | whatever the model decided to spend | median **$0.012**, hard ceiling per run (`MAX_RUN_COST_USD`) |

How each number was measured, and what was not measured: [RESULTS.md](docs/RESULTS.md).

---

## Results and screenshots

> **Charts and screenshots coming soon.** The numbers above come from measured runs; the images are not made yet.

| Latency per run | Cost per run | Provider outage during a run |
|:---:|:---:|:---:|
| _parallel vs one at a time_ | _each run against the ceiling_ | _a provider breaks, calls fail over_ |

<!-- | ![Latency per run](docs/screenshots/chart-latency.png) | ![Cost per run](docs/screenshots/chart-cost.png) | ![Outage run](docs/screenshots/outage-run.png) | -->

| Web UI during a run | Finished report | Run trace |
|:---:|:---:|:---:|
| _each agent step appears live_ | _`[F-xxx]` citations and references_ | _tokens, cost and latency per step_ |

<!-- | ![Web UI during a run](docs/screenshots/ui-running.png) | ![Finished report](docs/screenshots/report-citations.png) | ![Run trace](docs/screenshots/run-trace.png) | -->

---

## Part of a connected system

This is one of four projects that work together. Each has its own repo and is useful on its own.

| Project | What it does | How it connects here |
|---|---|---|
| [Self-Healing LLM Gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) | Routes AI calls across providers, trips circuit breakers, fails over, tracks cost | every AI call in this repo goes through it |
| [Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) | Answers questions about arXiv papers with a knowledge graph plus vector search | optional second source of evidence for the researchers |
| [LLM-as-judge](https://github.com/HarshaVardhanRobba/LLM-as-judge) | Scores AI answers against a rubric, calibrated against human labels (in progress) | judges Graph RAG answers today; not connected here yet |

How they fit together: [ECOSYSTEM.md](docs/ECOSYSTEM.md).

---

## Setup info

### Prerequisites

| | Windows | Linux | macOS |
|---|---|---|---|
| **Docker** | [Docker Desktop](https://www.docker.com/products/docker-desktop/) | [Docker Engine](https://docs.docker.com/engine/install/) + Compose plugin | [Docker Desktop](https://www.docker.com/products/docker-desktop/) |
| **Python 3.13** (tests only) | [python.org](https://www.python.org/downloads/) | your package manager | `brew install python@3.13` |

You also need a [Tavily](https://tavily.com) API key for web search, and the
[LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) running with a key for the
`research-assistant` tenant. The gateway holds the AI provider keys; this project never sees them.

### 1. Clone

```bash
git clone https://github.com/HarshaVardhanRobba/Multi-agent-research-assistance.git
cd Multi-agent-research-assistance
```

### 2. Set the environment

```bash
cp .env.example .env                 # Linux and macOS
Copy-Item .env.example .env          # Windows (PowerShell)
```

Then fill in these values in `.env`:

| Variable | Value |
|---|---|
| `API_AUTH_TOKEN` | any random string of 16+ characters: `python -c "import secrets; print(secrets.token_hex(24))"` |
| `GATEWAY_KEY` | your `research-assistant` key from the LLM gateway |
| `TAVILY_API_KEY` | your Tavily key |
| `GRAPHRAG_URL` | optional: `http://127.0.0.1:8002` to use Graph RAG as a second source |

### 3. Start it

Same on every OS:

```bash
docker network create llm-net        # first time only; lets this project reach the gateway
docker compose up -d                 # Redis, the API on :8001, the web UI on 127.0.0.1:8502
```

### 4. Ask a question

Open **http://localhost:8502**, type a question, and press *Start research*.

<details>
<summary>Or call the API from a terminal</summary>

Linux and macOS:

```bash
export API_AUTH_TOKEN="<the token from .env>"
curl -X POST http://localhost:8001/research \
  -H "Authorization: Bearer $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"question": "How do LangGraph checkpointers persist agent state?"}'
```

Windows (PowerShell's `curl` is a different command, so use `Invoke-RestMethod`):

```powershell
$env:API_AUTH_TOKEN = "<the token from .env>"
Invoke-RestMethod -Method Post -Uri http://localhost:8001/research `
  -Headers @{ Authorization = "Bearer $env:API_AUTH_TOKEN" } -ContentType "application/json" `
  -Body '{"question": "How do LangGraph checkpointers persist agent state?"}'
```

Every endpoint is listed in [API.md](docs/API.md).

</details>

### 5. Run the tests (optional)

The tests run offline and need no keys.

```bash
# Linux and macOS
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

```powershell
# Windows (PowerShell)
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
```

Every setting, the Docker services and the Graph RAG link: [SETUP.md](docs/SETUP.md).

---

## Project structure

```text
.
├── src/
│   ├── api.py              # web API: start a run, read it, stream its progress
│   ├── graph.py            # the state machine that connects the agents and saves each step
│   ├── agents.py           # planner, researcher, supervisor and writer
│   ├── llm.py              # every AI call, sent through the LLM gateway
│   ├── budget.py           # token, search, time and cost limits
│   ├── search.py           # web search (Tavily)
│   ├── extract.py          # safe page download and text extraction
│   ├── sources.py          # URL rules, quote checks, citation checks
│   ├── report.py           # turns findings into the final cited report
│   ├── graphrag_client.py  # optional Graph RAG source
│   └── store.py            # runs, snapshots, locks and events in Redis
├── frontend/               # Streamlit web UI
├── scripts/                # live checks and the evaluation script
├── tests/                  # offline tests
└── docs/                   # results, architecture, setup, API, testing
```

---

## Learn more

| Document | What is in it |
|---|---|
| [Results](docs/RESULTS.md) | every measured number, the outage run, what is not measured |
| [Architecture](docs/ARCHITECTURE.md) | system diagram, run flow, gateway routing, the Graph RAG link, design decisions, what did not work |
| [Setup and deployment](docs/SETUP.md) | install, Docker Compose services, every configuration variable |
| [API and code map](docs/API.md) | endpoints, request and response shapes, what each file does |
| [Testing](docs/TESTING.md) | the offline suite, the live check scripts, the outage demo |
| [Connected projects](docs/ECOSYSTEM.md) | the gateway, Graph RAG and LLM-as-judge, and how they fit together |

## Tech stack

| Layer | Technology |
|---|---|
| Agents | LangGraph |
| AI calls | the self-healing LLM gateway (OpenAI-compatible) |
| Web search and reading | Tavily, httpx, trafilatura |
| Run state | Redis |
| API | FastAPI with server-sent events |
| Web UI | Streamlit |
| Validation | Pydantic |

## Inspiration

This started with research I wanted to do myself. Asking a model directly gave confident answers that I could not
check, and the agent tools I tried either cited sources they had never read, kept spending without stopping, or lost
everything when they crashed. I needed something I could trust with a real question.

So I thought about what a careful human researcher does: plan the sub-questions, read the actual pages, keep only
what the sources really say, and write it up with references. Then I searched for how others build multi-agent
research systems for production, and found the pieces that make that dependable: typed hand-offs between agents,
budgets enforced in code instead of prompts, durable state, step-level tracing, and a gateway that keeps model calls
running when a provider fails. This project puts those pieces together.

## Contributing and license

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Released under the [MIT License](LICENSE).

<div align="center">
<sub>Built with LangGraph, FastAPI, Redis and Streamlit.</sub>
</div>
