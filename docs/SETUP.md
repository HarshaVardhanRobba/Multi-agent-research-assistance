# Setup and deployment

[← Back to README](../Readme.md)

## Prerequisites

- Docker with Docker Compose
- Python 3.13
- A [Tavily](https://tavily.com) API key
- The [self-healing LLM gateway](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) running, with a
  `research-assistant` tenant key. Provider keys (OpenAI, NVIDIA NIM, Gemini, ...) live only in the gateway.

| OS | Docker | Python 3.13 |
|---|---|---|
| Windows | [Docker Desktop](https://www.docker.com/products/docker-desktop/) | [python.org](https://www.python.org/downloads/) installer |
| Linux | [Docker Engine](https://docs.docker.com/engine/install/) with the Compose plugin; add yourself to the `docker` group or use `sudo` | your package manager |
| macOS | [Docker Desktop](https://www.docker.com/products/docker-desktop/) | `brew install python@3.13` or the [python.org](https://www.python.org/downloads/) installer |

## Install and start

Run from the repo folder. After copying `.env.example`, fill in the values in the table below.

**Windows (PowerShell)**

```powershell
docker network create llm-net             # once; shared with the gateway's compose stack
Copy-Item .env.example .env               # then fill in the values below
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
docker compose up -d                      # Redis, the API on :8001, the UI on 127.0.0.1:8502
```

**Linux and macOS (bash or zsh)**

```bash
docker network create llm-net             # once; shared with the gateway's compose stack
cp .env.example .env                      # then fill in the values below
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
docker compose up -d                      # Redis, the API on :8001, the UI on 127.0.0.1:8502
```

The Python environment is only needed for the check scripts and tests; the stack itself runs in Docker.

| Variable | Value | Required |
|---|---|---|
| `API_AUTH_TOKEN` | 16+ characters, not a placeholder, e.g. `python -c "import secrets; print(secrets.token_hex(24))"` | yes, the API will not start without it |
| `GATEWAY_URL` | `http://localhost:8000/v1` on the host. `docker-compose.yml` sets `http://gateway:8000/v1` for the API container | yes |
| `GATEWAY_KEY` | the gateway's `research-assistant` tenant key (from its `GATEWAY_KEYS`) | yes |
| `TAVILY_API_KEY` | your Tavily key | not checked at start-up, but live search fails without it |
| `GRAPHRAG_URL` | `http://127.0.0.1:8002` on the host; the API container uses `http://host.docker.internal:8002` | no; empty turns GraphRAG off |

Quick checks before a full run (the first makes one `smart` call through the gateway; the second is optional and
must end with `[ OK ]`):

```powershell
# Windows
.\.venv\Scripts\python.exe scripts/try_planner.py "How does Redis persist data to disk?"
.\.venv\Scripts\python.exe scripts/check_graphrag.py "How does DuetRAG improve retrieval-augmented generation?"
```

```bash
# Linux and macOS
.venv/bin/python scripts/try_planner.py "How does Redis persist data to disk?"
.venv/bin/python scripts/check_graphrag.py "How does DuetRAG improve retrieval-augmented generation?"
```

Open **http://localhost:8502**, type a question and press *Start research*. The page shows each step live, then the
cited report (downloadable as Markdown), the sub-questions with the supervisor's decisions, every finding with its
quote, every source with its fetch status, and the step-by-step trace. The UI calls the API server-side, so the
token stays out of the browser.

## Connecting Graph RAG (optional)

1. Start the [Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) stack in its own folder:
   `docker compose up -d` (backend on 8002, UI on 8501).
2. Optional but recommended: put the same random value in Graph RAG's `.env` as `API_KEY=` and in this project's
   `.env` as `GRAPHRAG_TOKEN=`, then recreate Graph RAG's containers:
   `docker compose up -d --force-recreate backend frontend` (a plain restart does not reload `.env`).
3. In this project's `.env`: `GRAPHRAG_URL=http://127.0.0.1:8002`. To turn Graph RAG off only inside Docker, set
   `GRAPHRAG_DOCKER_URL=` (empty).
4. Run `scripts/check_graphrag.py` (above).

## Deployment

Local Docker Compose only (`docker-compose.yml`). The gateway runs in its own compose stack; the two meet on the
external `llm-net` network.

| Service | Ports | Networks | Notes |
|---|---|---|---|
| `redis` | `6379:6379` | default | `redis:7-alpine` with `--appendonly yes`; data in volume `redis_data`; healthcheck `redis-cli ping` |
| `api` | `8001:8000` (8000 belongs to the gateway, 8002 to Graph RAG) | default, `llm-net` | built from `Dockerfile`, runs as a non-root user; reads `.env`; healthcheck `GET /health`; starts after Redis is healthy |
| `frontend` | `127.0.0.1:8502:8501` (this machine only) | default | Streamlit, built from `frontend/`; gets only `API_AUTH_TOKEN` and `API_BASE_URL=http://api:8000`, not the whole `.env`; healthcheck on Streamlit's `/_stcore/health`; starts after the API is healthy |

- `api` and `frontend` restart `unless-stopped`.
- `API_AUTH_TOKEN` is required: compose will not start the frontend without it, and the API will not start if it is
  missing, shorter than 16 characters or a placeholder.
- Only the API joins `llm-net`; Redis and the frontend cannot reach the gateway.

| After | Run |
|---|---|
| editing `.env` | `docker compose up -d --force-recreate api` (a restart does not reload `env_file`) |
| changing code | `docker compose up -d --build` |

## Configuration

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
| `GRAPHRAG_TOKEN` | empty | must equal `API_KEY` in Graph RAG's `.env` |
| `LOCK_TTL_SECONDS` | 30 | per-run lock lifetime |
| `SWEEP_INTERVAL_SECONDS` | 15 | how often unfinished runs are picked up |
