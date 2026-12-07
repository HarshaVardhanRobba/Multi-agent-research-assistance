# Contributing

Thanks for taking a look. Issues and pull requests are welcome.

## Development setup

```powershell
python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
```

The test suite runs offline: the model, search and web pages are faked, and Redis is fakeredis. No keys, gateway or
Docker are needed. To run the full stack, see [docs/SETUP.md](docs/SETUP.md).

## Before you open a pull request

- `pytest -q` passes.
- New behaviour has a test. Budgets, citation checks and failure paths are the parts most worth testing.
- Caps and checks stay in code. Do not move a limit into a prompt.
- Model calls go through `src/llm.py` and name a request class (`fast`, `smart`), never a provider model.
- No secrets in commits. `.env` is gitignored; add new settings to `.env.example` and to the configuration table in
  [docs/SETUP.md](docs/SETUP.md).
- If a change moves a measured number, update [docs/RESULTS.md](docs/RESULTS.md) with the new measurement and its
  date. Do not estimate.

## Reporting a bug

Open an issue with the question you asked, the `run_id`, and the relevant part of `GET /research/{run_id}/trace`.
The trace usually shows which step went wrong. Remove anything private from it first.
