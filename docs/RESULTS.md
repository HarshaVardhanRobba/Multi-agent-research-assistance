# Results

Every number on this page was measured on real runs. Anything not measured is listed under
[Not measured](#not-measured).

[← Back to README](../Readme.md)

## Research runs (direct model calls, 2026-11-30)

Measured before the LLM gateway was added: `gpt-4o-mini` for every role, Tavily search, and the default budgets
(150k tokens, 15 searches, $1.00, 240 s). `scripts/evaluate.py` checked each run:

- the report is not the code fallback
- every `[F-xxx]` maps to a validated finding
- every cited web page was actually fetched
- the trace has planner, researcher, supervisor and writer steps
- the caps held
- the event stream ended cleanly

| Metric | Sub-questions in parallel (current) | One at a time (earlier build) |
|---|---|---|
| Runs measured | 8 | 5 |
| Runs passing every evaluation check | 8 / 8 | 5 / 5 |
| Median time, question to cited report | **67.8 s** (range 57.8–85.9 s) | 169.9 s (range 150.7–196.8 s) |
| Median tokens per run | 61,780 (39k–95k) | 56,160 (42k–65k) |
| Median cost per run | **$0.012** ($0.008–$0.018) | $0.011 ($0.008–$0.012) |
| Median web searches per run | 11.5 (cap 15) | 11 (cap 15) |
| Median cited findings per report | 36 | 30 |
| Citations pointing at unknown findings left in the text | 0 | 0 |

Running sub-questions in parallel cut median latency by 2.5x for about the same tokens and cost.

## Provider outage during a run (through the gateway)

`scripts/e2e_research.py` in the [gateway repo](https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway) breaks
the gateway's first-choice provider (Groq at the time; the gateway now puts NVIDIA NIM first) partway through a
research run.

| Metric | Value |
|---|---|
| Run outcome | **completed, in 48 s** |
| Gateway calls | 29 |
| Calls served by OpenAI after failover | 28 |
| Run cost | $0.028 |
| Who served what | the planner ran before the break (Groq); the researcher (24 calls), supervisor (3) and writer (1) were served by OpenAI after Groq's breaker opened, within 9 s |
| Cost attribution | the gateway's dashboard showed cost by feature for planner, researcher, supervisor and writer separately |

## What each property rests on

| Property | How it holds | Evidence |
|---|---|---|
| Citation validity | Unknown citation ids are stripped in code and listed in the report's verification notes | offline tests + every live run above |
| Run durability | State, snapshot and active-run set commit to Redis in one transaction per step; a restarted worker resumes from the last committed step | offline crash-and-resume tests; one live run killed by a container rebuild resumed as attempt 2 without re-planning |
| Cost enforcement | Token, search, time and cost caps checked in code before every search and model call, with a reserve kept for the writer; the run's dollar ceiling is read from the gateway after every agent step | offline budget and gateway-cost tests |
| Provider outages | The gateway retries and fails over; this project does not retry on top of it | the outage run above |
| Debuggability | Every step's input, output, tool calls, tokens, cost and latency via `GET /research/{id}/trace` | every live run above |

## Tests

275 test functions in 13 files, collected as 606 cases. Last run (2026-12-04): 576 passed, 30 skipped (the real-Redis
store tests, which need `REAL_REDIS_URL`), in 67 s. See [TESTING.md](TESTING.md).

## Not measured

- p95 latency (too few runs)
- behaviour under concurrent users
- report quality beyond the automated citation checks
- the parallel-run table repeated through the gateway
- a formal kill test (a run killed on purpose mid-step and checked for resume)

## Charts

> 📊 **Coming soon.** Space for charts built from the measured runs above.

| Chart | Shows | Data source |
|---|---|---|
| Latency per run | time to cited report, parallel vs one at a time, all 13 runs | `data/eval_results.jsonl` (local, gitignored) |
| Cost and tokens per run | each run against the per-run ceiling | `data/eval_results.jsonl` (local, gitignored) |
| Outage run timeline | calls per provider over the run, the break, the failover | gateway dashboard |

<!--
Add the images under docs/screenshots/ and list them here:
![Latency per run](screenshots/chart-latency.png)
![Cost per run](screenshots/chart-cost.png)
![Outage run timeline](screenshots/outage-run.png)
-->

## Screenshots

> 🖼️ **Coming soon.**

| Screenshot | Shows |
|---|---|
| Streamlit UI during a run | each agent step appearing live |
| Finished report | `[F-xxx]` citations and the reference list |
| Run trace | agent, tool calls, tokens, cost and latency per step |
| Gateway dashboard during the outage run | the breaker opening and cost by feature for each agent |

<!--
Add the PNGs under docs/screenshots/ and list them here:
![Streamlit UI during a run](screenshots/ui-running.png)
![A finished report with citations](screenshots/report-citations.png)
![The run trace](screenshots/run-trace.png)
![Gateway dashboard during the outage run](screenshots/gateway-outage.png)
-->

## Demo video

> 🎬 **Coming soon.** A 90-second walkthrough from question to cited report, then the trace.
