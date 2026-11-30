"""Settings read from the environment (and .env). No model name has a built-in default."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

_PLACEHOLDERS = {
    "changeme",
    "change-me",
    "change_me",
    "replace-me",
    "replaceme",
    "placeholder",
    "your-token",
    "your_token",
    "your-token-here",
    "token",
    "secret",
    "xxx",
    "todo",
}


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _prices() -> dict[str, tuple[float, float]]:
    """MODEL_PRICES_JSON = {"model-id": [in_per_mtok, out_per_mtok]}. Bad or empty input gives {}."""
    raw = _env("MODEL_PRICES_JSON")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        out: dict[str, tuple[float, float]] = {}
        for model, pair in data.items():
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                return {}
            out[str(model)] = (float(pair[0]), float(pair[1]))
        return out
    except (ValueError, TypeError):
        return {}


def _all_prices(extract_model: str) -> dict[str, tuple[float, float]]:
    """MODEL_PRICES_JSON, plus EXTRACT_PRICE_* for the extract model when the table lacks it."""
    prices = _prices()
    price_in = _env("EXTRACT_PRICE_IN_PER_MTOK")
    price_out = _env("EXTRACT_PRICE_OUT_PER_MTOK")
    if extract_model and price_in and price_out and extract_model not in prices:
        prices[extract_model] = (
            _float("EXTRACT_PRICE_IN_PER_MTOK", 0.0),
            _float("EXTRACT_PRICE_OUT_PER_MTOK", 0.0),
        )
    return prices


def _model(name: str) -> str:
    """Role variable wins, else OPENAI_MODEL, else empty (no built-in default)."""
    return _env(name) or _env("OPENAI_MODEL")


def _is_placeholder(token: str) -> bool:
    t = token.strip().lower()
    return (
        t in _PLACEHOLDERS
        or (t.startswith("<") and t.endswith(">"))
        or t.startswith("your")
        or set(t) <= {"x", "-", "_"}
    )


@dataclass(frozen=True)
class Settings:
    # keys
    openai_api_key: str = ""
    tavily_api_key: str = ""
    api_auth_token: str = ""
    graphrag_url: str = ""
    graphrag_token: str = ""

    # API and storage
    rate_limit_per_minute: int = 20
    redis_url: str = "redis://localhost:6379/0"
    run_ttl_seconds: int = 86400

    # models
    planner_model: str = ""
    writer_model: str = ""
    extract_model: str = ""
    supervisor_model: str = ""
    extract_fallback_model: str = ""  # optional, empty means no fallback
    resolve_model: str = ""  # optional, falls back to supervisor_model
    reasoning_effort: str = ""
    model_prices: dict[str, tuple[float, float]] = field(default_factory=dict)

    # hard budgets
    max_sub_questions: int = 5
    max_searches_per_sub_question: int = 3
    max_total_searches: int = 15
    max_total_tokens: int = 150_000
    max_cost_usd: float = 1.00
    max_duration_seconds: float = 240
    max_revision_attempts: int = 1
    writer_reserve_fraction: float = 0.25
    writer_reserve_seconds: float = 45

    # run supervision
    lock_ttl_seconds: int = 30
    sweep_interval_seconds: int = 15

    # sources and extraction
    results_per_search: int = 4
    max_results_per_domain: int = 2
    max_claims_per_page: int = 3
    extraction_timeout_seconds: float = 10
    max_extracted_chars: int = 6000
    max_download_bytes: int = 2_000_000
    max_parallel_research: int = 5  # sub-questions researched at the same time (1 = one by one)

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "Settings":
        load_dotenv(env_file or ROOT / ".env", override=False)
        extract_model = _model("EXTRACT_MODEL")
        supervisor_model = _model("SUPERVISOR_MODEL")
        return cls(
            openai_api_key=_env("OPENAI_API_KEY"),
            tavily_api_key=_env("TAVILY_API_KEY"),
            api_auth_token=_env("API_AUTH_TOKEN"),
            graphrag_url=_env("GRAPHRAG_URL").rstrip("/"),
            graphrag_token=_env("GRAPHRAG_TOKEN"),
           
            rate_limit_per_minute=_int("RATE_LIMIT_PER_MINUTE", 20),
            redis_url=_env("REDIS_URL", "redis://localhost:6379/0"),
            run_ttl_seconds=_int("RUN_TTL_SECONDS", 86400),
            planner_model=_model("PLANNER_MODEL"),
            writer_model=_model("WRITER_MODEL"),
            
            extract_model=extract_model,
            supervisor_model=supervisor_model,
            
            extract_fallback_model=_env("EXTRACT_FALLBACK_MODEL"),
            resolve_model=_env("RESOLVE_MODEL") or supervisor_model,
            reasoning_effort=_env("OPENAI_REASONING_EFFORT"),
            model_prices=_all_prices(extract_model),
            
            max_sub_questions=_int("MAX_SUB_QUESTIONS", 5),
            max_searches_per_sub_question=_int("MAX_SEARCHES_PER_SUB_QUESTION", 3),
            max_total_searches=_int("MAX_TOTAL_SEARCHES", 15),
            max_total_tokens=_int("MAX_TOTAL_TOKENS", 150_000),
            max_cost_usd=_float("MAX_COST_USD", 1.00),
            max_duration_seconds=_float("MAX_DURATION_SECONDS", 240),
            max_revision_attempts=_int("MAX_REVISION_ATTEMPTS", 1),
            
            writer_reserve_fraction=_float("WRITER_RESERVE_FRACTION", 0.25),
            writer_reserve_seconds=_float("WRITER_RESERVE_SECONDS", 45),
            lock_ttl_seconds=_int("LOCK_TTL_SECONDS", 30),
            sweep_interval_seconds=_int("SWEEP_INTERVAL_SECONDS", 15),
            results_per_search=_int("RESULTS_PER_SEARCH", 4),
            
            max_results_per_domain=_int("MAX_RESULTS_PER_DOMAIN", 2),
            max_claims_per_page=_int("MAX_CLAIMS_PER_PAGE", 3),
            extraction_timeout_seconds=_float("EXTRACTION_TIMEOUT_SECONDS", 10),
            max_extracted_chars=_int("MAX_EXTRACTED_CHARS", 6000),
            max_download_bytes=_int("MAX_DOWNLOAD_BYTES", 2_000_000),
            max_parallel_research=max(1, _int("MAX_PARALLEL_RESEARCH", 5)),
        )

    def with_overrides(self, **kw) -> "Settings":
        return replace(self, **kw)

    def serving_problems(self) -> list[str]:
        """Everything that stops the API from serving. Empty list means ready."""
        problems: list[str] = []
        token = self.api_auth_token
        if not token:
            problems.append("API_AUTH_TOKEN is missing")
        elif _is_placeholder(token):  # checked before length so "changeme" gets the clearer message
            problems.append("API_AUTH_TOKEN is a placeholder value")
        elif len(token) < 16:
            problems.append("API_AUTH_TOKEN is shorter than 16 characters")
        if not self.openai_api_key:
            problems.append("OPENAI_API_KEY is missing")
        for role, value in (
            ("PLANNER_MODEL", self.planner_model),
            ("WRITER_MODEL", self.writer_model),
            ("EXTRACT_MODEL", self.extract_model),
            ("SUPERVISOR_MODEL", self.supervisor_model),
        ):
            if not value:
                problems.append(f"{role} is unset (set it or OPENAI_MODEL)")
        if not 0 <= self.max_revision_attempts <= 2:
            problems.append(
                f"MAX_REVISION_ATTEMPTS must be 0 to 2, got {self.max_revision_attempts}"
            )
        if not 0.05 <= self.writer_reserve_fraction <= 0.6:
            problems.append(
                f"WRITER_RESERVE_FRACTION must be 0.05 to 0.6, got {self.writer_reserve_fraction}"
            )
        return problems
