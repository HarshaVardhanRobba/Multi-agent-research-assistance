<h1 align="center">Multi-Agent Research Assistant</h1>

<p align="center">
  <em>Ask a research question, get a fully cited report in about a minute. Every claim is checked, every run can be traced, and no run can overspend.</em>
</p>

<p align="center">
  <a href="docs/RESULTS.md"><strong>Results</strong></a> ·
  <a href="docs/ARCHITECTURE.md"><strong>Architecture</strong></a> ·
  <a href="docs/SETUP.md"><strong>Setup</strong></a> ·
  <a href="docs/API.md"><strong>API</strong></a> ·
  <a href="docs/TESTING.md"><strong>Testing</strong></a> ·
  <a href="docs/ECOSYSTEM.md"><strong>Connected projects</strong></a>
</p>

<p align="center">
  <img alt="Python 3.13" src="https://img.shields.io/badge/python-3.13-3776AB"/>
  <img alt="LangGraph" src="https://img.shields.io/badge/orchestration-LangGraph-1C3C3C"/>
  <img alt="Tests" src="https://img.shields.io/badge/tests-576%20passed-34D058"/>
  <img alt="Docker Compose" src="https://img.shields.io/badge/deploy-Docker%20Compose-2496ED"/>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue"/></a>
</p>

**Multi-Agent Research Assistant** takes a question, splits it into sub-questions, researches each one on the live
web at the same time, and writes a report where every claim cites a finding that was checked against the page it
came from. It is built around the three things most agent demos lack: state that survives a crash, budgets enforced
in code, and a step-by-step trace of every run. Every model call goes through a
[self-healing LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway), so a run keeps going
when a model provider goes down.

**Highlights**.

- ⚡ **fast:** median **67.8 s** from question to cited report, 2.5x faster than researching sub-questions one by one ([results](docs/RESULTS.md))
- 💵 **cheap and capped:** median **$0.012** per report; token, search, time and dollar caps are checked in code, never in prompts
- 🔗 **cited and checked:** a claim is kept only if its quote is really on the fetched page; citations to unknown findings are stripped in code (0 left in 8 of 8 evaluated runs)
- 💾 **durable:** every step is committed to Redis, so a killed worker's run resumes from the last finished step
- 🔍 **traceable:** `GET /research/{id}/trace` shows what each agent received, produced, called and spent
- 🛟 **outage-proof:** with the first-choice provider broken mid-run, a run still completed in **48 s**, 28 of 29 calls served by a backup provider
- 🧩 **connected:** can pull cited evidence from arXiv papers through [Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) as a second source
- 🖥️ **usable:** a Streamlit UI shows each step live, then the report, findings, sources and trace

```powershell
docker network create llm-net; docker compose up -d   # then open http://localhost:8502
```

_Needs the [LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) running and a few keys in
`.env`. Jump to [setup info](#setup-info) or the full [setup guide](docs/SETUP.md)._

## Demo

> 🎬 **Demo video coming soon.** A 90-second walkthrough: a question goes in, the agents work live, a cited report
> comes out, then the trace is opened.

<!--
Replace the placeholder above with the video once it is recorded, e.g.:
[![90-second demo](docs/screenshots/demo-thumbnail.png)](https://www.youtube.com/watch?v=VIDEO_ID)
-->

## The problem

Ask one model call to research a question and you get an answer with no reliable sources. Wrap it in an agent loop
and new problems appear:

- **Invented citations.** Asked to cite only the sources it received, the writer model still cited sources it had
  never seen.
- **Runaway cost.** The model decides when it is done. Asked whether another revision was "worth it", it almost
  always said yes.
- **Lost work.** If the process dies mid-run, the run starts over or is lost.
- **No way to debug.** When the answer is wrong, nothing shows which step went wrong or what it was given.
- **One provider, one point of failure.** When the model provider has an outage, every run fails with it.

> 🖼️ **Image coming soon:** _a typical agent run going wrong: an invented citation, a runaway loop, or a lost run._

<!--
Add the image under docs/screenshots/ and replace the placeholder above with:
![The problem](docs/screenshots/problem.png)
-->

## How it solves it

**A planner, parallel researchers, a supervisor and a writer, on a LangGraph state machine.** Each agent returns a
typed Pydantic schema, so every hand-off can be checked by code.

- **Evidence before prose.** Researchers search with Tavily, fetch the full page through an SSRF guard, and extract
  claims with exact quotes. A claim survives only if its quote is on the page. The writer sees only these findings,
  and code removes any citation that does not match one.
- **Budgets in code.** Sub-questions, searches, tokens, active time and dollars are counters checked before every
  search and model call, with a reserve kept so the writer always runs. The supervisor can send a sub-question back
  once; the graph enforces that, not the prompt.
- **State in Redis after every step.** State and a snapshot are committed in one transaction, with a lock per run. A
  sweeper picks up runs whose worker died and continues them from the last committed step.
- **A trace for every run.** Input, output, tool calls, tokens, cost and latency per step, served by the API and
  shown in the UI.
- **Failures are states, not crashes.** A search that is rate-limited or a page behind a paywall becomes a status the
  supervisor can route around.
- **A gateway in front of the models.** Agents ask for a request class (`smart` or `fast`), never a model. The gateway
  picks the provider, fails over when one breaks, and reports the real cost of each run back to this project.

> 🖼️ **Image coming soon:** _the agent flow: planner, parallel researchers, supervisor and writer, with Redis, the
> gateway and Graph RAG around them._

<!--
Add the image under docs/screenshots/ and replace the placeholder above with:
![How it works](docs/screenshots/how-it-works.png)
-->

See [ARCHITECTURE.md](docs/ARCHITECTURE.md) for the diagrams, the design decisions and what did not work.

## Before and after

| | Before | After |
|---|---|---|
| Time to a cited report | 169.9 s median, sub-questions one at a time | **67.8 s** median, sub-questions in parallel |
| Citations to sources the writer never received | the first writer produced them | **0** left in any evaluated report: checked in code |
| Revisions | the model kept asking for more | capped at **1** per sub-question, in the graph |
| Search results | truncated snippets passed to the writer | full page fetched; quotes verified on the page |
| First-choice provider down | a single provider gave **0%** availability during a forced outage (gateway benchmark) | research run **completed in 48 s**, 28 of 29 calls failed over |
| Cost of a run | whatever the model decided to spend | median **$0.012**, hard ceiling per run (`MAX_RUN_COST_USD`) |

Numbers and how they were measured: [RESULTS.md](docs/RESULTS.md).

## Results in pictures

> 📊 **Charts coming soon.** The numbers above come from measured runs; the charts that show them are not made yet.

| Latency per run | Cost per run | Provider outage during a run |
|---|---|---|
| _chart: time to cited report, parallel vs one at a time_ | _chart: cost per run against the per-run ceiling_ | _gateway dashboard: provider breaks, calls fail over, the run completes_ |

<!--
Add the images under docs/screenshots/ and replace the table above with:
| ![Latency per run](docs/screenshots/chart-latency.png) | ![Cost per run](docs/screenshots/chart-cost.png) | ![Outage run](docs/screenshots/outage-run.png) |
-->

## Screenshots

> 🖼️ **Screenshots coming soon.**

| Streamlit UI during a run | Finished report with citations | Run trace |
|---|---|---|
| _each agent step appears live_ | _`[F-xxx]` citations and the reference list_ | _agent, tool calls, tokens, cost and latency per step_ |

<!--
Add the PNGs under docs/screenshots/ and replace the table above with:
| ![Streamlit UI during a run](docs/screenshots/ui-running.png) | ![Report with citations](docs/screenshots/report-citations.png) | ![Run trace](docs/screenshots/run-trace.png) |
-->

## Part of a connected system

This is one of four projects that work together. Each one has its own repo, and each is useful alone.

| Project | What it does | How it connects here |
|---|---|---|
| 🛟 [Self-Healing LLM Gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) | Routes model calls across providers, trips circuit breakers, fails over, attributes cost | every model call in this repo goes through it |
| 🕸️ [Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) | Answers questions about arXiv papers with a knowledge graph plus vector search | optional second evidence source for the researchers |
| ⚖️ [LLM-as-judge](https://github.com/HarshaVardhanRobba/LLM-as-judge) | Scores answers against a rubric, calibrated against human labels; in progress | currently judges Graph RAG answers; not connected here yet |

More in [ECOSYSTEM.md](docs/ECOSYSTEM.md).

## Setup info

**Prerequisites (every OS).**

- Docker with Docker Compose
- Python 3.13
- A [Tavily](https://tavily.com) API key
- The [LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) running, with a
  `research-assistant` tenant key

**Configure (every OS).** Copy `.env.example` to `.env` (the commands are below) and set these three values:

| Variable | Value |
|---|---|
| `API_AUTH_TOKEN` | 16+ random characters; make one with `python -c "import secrets; print(secrets.token_hex(24))"` |
| `GATEWAY_KEY` | the gateway's `research-assistant` tenant key |
| `TAVILY_API_KEY` | your Tavily key |

Once the stack is up, open http://localhost:8502 and press *Start research*. Full details, including the optional
Graph RAG link, are in [docs/SETUP.md](docs/SETUP.md).

### Windows

Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and Python 3.13 from
[python.org](https://www.python.org/downloads/). Run in PowerShell, from the repo folder:

```powershell
Copy-Item .env.example .env              # then edit .env
docker network create llm-net            # once; shared with the gateway
docker compose up -d                     # Redis, the API on :8001, the UI on 127.0.0.1:8502
```

Call the API (PowerShell's `curl` is a different command, so use `Invoke-RestMethod`):

```powershell
$env:API_AUTH_TOKEN = "<the token from .env>"
Invoke-RestMethod -Method Post -Uri http://localhost:8001/research `
  -Headers @{ Authorization = "Bearer $env:API_AUTH_TOKEN" } -ContentType "application/json" `
  -Body '{"question": "How do LangGraph checkpointers persist agent state?"}'
```

Run the tests (offline, no keys needed):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
```

### Linux

Install [Docker Engine](https://docs.docker.com/engine/install/) with the Compose plugin, and Python 3.13 from your
package manager. If `docker` needs `sudo`, add yourself to the `docker` group or prefix the docker commands with
`sudo`.

```bash
cp .env.example .env                     # then edit .env
docker network create llm-net            # once; shared with the gateway
docker compose up -d                     # Redis, the API on :8001, the UI on 127.0.0.1:8502
```

Call the API:

```bash
export API_AUTH_TOKEN="<the token from .env>"
curl -X POST http://localhost:8001/research \
  -H "Authorization: Bearer $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"question": "How do LangGraph checkpointers persist agent state?"}'
```

Run the tests (offline, no keys needed):

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

### macOS

Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and Python 3.13
(`brew install python@3.13`, or the installer from [python.org](https://www.python.org/downloads/)). Run in
Terminal, from the repo folder:

```bash
cp .env.example .env                     # then edit .env
docker network create llm-net            # once; shared with the gateway
docker compose up -d                     # Redis, the API on :8001, the UI on 127.0.0.1:8502
```

Calling the API works the same as on Linux (`export` the token, then `curl`).

Run the tests (offline, no keys needed):

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

## Learn more

| Document | What is in it |
|---|---|
| [Results](docs/RESULTS.md) | every measured number, the outage run, what is not measured, screenshots |
| [Architecture](docs/ARCHITECTURE.md) | system diagram, run flow, gateway routing, the Graph RAG link, design decisions, what did not work, stack |
| [Setup and deployment](docs/SETUP.md) | install, Docker Compose services, every configuration variable |
| [API and code map](docs/API.md) | endpoints, request and response shapes, what each source file does |
| [Testing](docs/TESTING.md) | the offline suite, the live check scripts, the outage demo |
| [Connected projects](docs/ECOSYSTEM.md) | the gateway, Graph RAG and LLM-as-judge, and how they fit together |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Bug reports are most useful with the `run_id` and the relevant part of its
trace.

## License

[MIT](LICENSE).

## Inspiration ✨

This started with research I wanted to do myself. Asking a model directly gave confident answers that I could not
check, and the agent tools I tried either cited sources they had never read, kept spending without stopping, or lost
everything when they crashed. I needed something I could trust with a real question.

So I thought about what a careful human researcher does: plan the sub-questions, read the actual pages, keep only
what the sources really say, and write it up with references. Then I searched for how others build multi-agent
research systems for production, and found the pieces that make that dependable: typed hand-offs between agents,
budgets enforced in code instead of prompts, durable state, step-level tracing, and a gateway that keeps model calls
running when a provider fails. This project puts those pieces together.
