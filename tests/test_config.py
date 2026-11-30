"""Settings in src/config.py: env parsing, model fallback, prices, overrides, serving_problems."""

import dataclasses
from typing import Any

import pytest

from config import Settings
from conftest import CONFIG_VARS

VALID_TOKEN = "a3f9c1e7b2d84f60a1c5e9d3"  # 24 random-looking characters, not a placeholder
ROLE_VARS = {
    "PLANNER_MODEL": "planner_model",
    "WRITER_MODEL": "writer_model",
    "EXTRACT_MODEL": "extract_model",
    "SUPERVISOR_MODEL": "supervisor_model",
}


def valid_settings(**kw: Any) -> Settings:
    data: dict[str, Any] = dict(
        openai_api_key="sk-test",
        api_auth_token=VALID_TOKEN,
        planner_model="m",
        writer_model="m",
        extract_model="m",
        supervisor_model="m",
    )
    data.update(kw)
    return Settings(**data)


def test_clean_env_covers_the_main_variables():
    for name in ["OPENAI_API_KEY", "TAVILY_API_KEY", "API_AUTH_TOKEN", "OPENAI_MODEL", "MODEL_PRICES_JSON", *ROLE_VARS]:
        assert name in CONFIG_VARS


# ── Defaults ─────────────────────────────────────────────────────────────


NUMERIC_DEFAULTS = {
    "rate_limit_per_minute": 20,
    "run_ttl_seconds": 86400,
    "max_sub_questions": 5,
    "max_searches_per_sub_question": 3,
    "max_total_searches": 15,
    "max_total_tokens": 150_000,
    "max_cost_usd": 1.00,
    "max_duration_seconds": 240,
    "max_revision_attempts": 1,
    "writer_reserve_fraction": 0.25,
    "writer_reserve_seconds": 45,
    "lock_ttl_seconds": 30,
    "sweep_interval_seconds": 15,
    "results_per_search": 4,
    "max_results_per_domain": 2,
    "max_claims_per_page": 3,
    "extraction_timeout_seconds": 10,
    "max_extracted_chars": 6000,
    "max_download_bytes": 2_000_000,
}


@pytest.mark.parametrize("field, expected", NUMERIC_DEFAULTS.items())
def test_clean_env_numeric_defaults(clean_env, field, expected):
    assert getattr(Settings.from_env(), field) == expected


def test_clean_env_string_defaults(clean_env):
    s = Settings.from_env()
    assert s.openai_api_key == ""
    assert s.tavily_api_key == ""
    assert s.api_auth_token == ""
    assert s.redis_url == "redis://localhost:6379/0"
    assert s.model_prices == {}


def test_every_numeric_default_matches_the_dataclass(clean_env):
    # from_env and the dataclass field defaults must agree, or Settings() and from_env() drift apart.
    from_env, bare = Settings.from_env(), Settings()
    for name in NUMERIC_DEFAULTS:
        assert getattr(from_env, name) == getattr(bare, name), name


# ── Each variable is read ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "var, field, value",
    [
        ("OPENAI_API_KEY", "openai_api_key", "sk-abc"),
        ("TAVILY_API_KEY", "tavily_api_key", "tvly-abc"),
        ("API_AUTH_TOKEN", "api_auth_token", VALID_TOKEN),
        ("PLANNER_MODEL", "planner_model", "p-model"),
        ("WRITER_MODEL", "writer_model", "w-model"),
        ("EXTRACT_MODEL", "extract_model", "e-model"),
        ("SUPERVISOR_MODEL", "supervisor_model", "s-model"),
        ("REDIS_URL", "redis_url", "redis://redis:6379/1"),
    ],
)
def test_string_variables_are_read(clean_env, var, field, value):
    clean_env.setenv(var, value)
    assert getattr(Settings.from_env(), field) == value


@pytest.mark.parametrize(
    "var, field, raw, expected",
    [
        ("MAX_SUB_QUESTIONS", "max_sub_questions", "3", 3),
        ("MAX_SEARCHES_PER_SUB_QUESTION", "max_searches_per_sub_question", "2", 2),
        ("MAX_TOTAL_SEARCHES", "max_total_searches", "9", 9),
        ("MAX_TOTAL_TOKENS", "max_total_tokens", "50000", 50000),
        ("MAX_COST_USD", "max_cost_usd", "0.5", 0.5),
        ("MAX_DURATION_SECONDS", "max_duration_seconds", "120", 120.0),
        ("MAX_REVISION_ATTEMPTS", "max_revision_attempts", "2", 2),
        ("WRITER_RESERVE_FRACTION", "writer_reserve_fraction", "0.3", 0.3),
        ("RESULTS_PER_SEARCH", "results_per_search", "6", 6),
        ("LOCK_TTL_SECONDS", "lock_ttl_seconds", "60", 60),
        ("MAX_EXTRACTED_CHARS", "max_extracted_chars", " 8000 ", 8000),  # surrounding spaces are trimmed
    ],
)
def test_numeric_variables_are_read(clean_env, var, field, raw, expected):
    clean_env.setenv(var, raw)
    assert getattr(Settings.from_env(), field) == expected


def test_empty_numeric_variable_uses_default(clean_env):
    clean_env.setenv("MAX_TOTAL_SEARCHES", "")
    assert Settings.from_env().max_total_searches == 15


# ── Model fallback ───────────────────────────────────────────────────────


def test_only_openai_model_fills_all_roles(clean_env):
    clean_env.setenv("OPENAI_MODEL", "base-model")
    s = Settings.from_env()
    for field in ROLE_VARS.values():
        assert getattr(s, field) == "base-model"


def test_role_variable_wins_for_its_role_only(clean_env):
    clean_env.setenv("OPENAI_MODEL", "base-model")
    clean_env.setenv("PLANNER_MODEL", "planner-special")
    s = Settings.from_env()
    assert s.planner_model == "planner-special"
    assert s.writer_model == s.extract_model == s.supervisor_model == "base-model"


def test_no_model_set_means_empty_strings(clean_env):
    s = Settings.from_env()
    for field in ROLE_VARS.values():
        assert getattr(s, field) == ""


# ── MODEL_PRICES_JSON ────────────────────────────────────────────────────


def test_valid_prices_json_becomes_dict(clean_env):
    clean_env.setenv("MODEL_PRICES_JSON", '{"m-a": [0.15, 0.6], "m-b": [2, 10]}')
    assert Settings.from_env().model_prices == {"m-a": (0.15, 0.6), "m-b": (2.0, 10.0)}


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not json",
        "{broken",
        "[1, 2]",
        '"a string"',
        "42",
        '{"m": [1]}',
        '{"m": [1, 2, 3]}',
        '{"m": "1,2"}',
        '{"m": ["a", "b"]}',
        '{"m": [null, 1]}',
        '{"m": {"in": 1, "out": 2}}',
    ],
)
def test_bad_prices_json_becomes_empty_dict(clean_env, raw):
    clean_env.setenv("MODEL_PRICES_JSON", raw)
    assert Settings.from_env().model_prices == {}


# ── Non-numeric values: the source RAISES, it does not fall back ─────────


@pytest.mark.parametrize("var", ["MAX_TOTAL_TOKENS", "MAX_SUB_QUESTIONS", "LOCK_TTL_SECONDS", "MAX_REVISION_ATTEMPTS"])
def test_non_numeric_int_raises_naming_the_variable(clean_env, var):
    clean_env.setenv(var, "lots")
    with pytest.raises(ValueError, match=var):
        Settings.from_env()


def test_float_written_into_int_variable_raises(clean_env):
    clean_env.setenv("MAX_TOTAL_SEARCHES", "2.5")
    with pytest.raises(ValueError, match="MAX_TOTAL_SEARCHES"):
        Settings.from_env()


@pytest.mark.parametrize("var", ["MAX_COST_USD", "WRITER_RESERVE_FRACTION", "MAX_DURATION_SECONDS"])
def test_non_numeric_float_raises_naming_the_variable(clean_env, var):
    clean_env.setenv(var, "one dollar")
    with pytest.raises(ValueError, match=var):
        Settings.from_env()


# ── with_overrides and frozen ────────────────────────────────────────────


def test_with_overrides_returns_new_object_and_keeps_original():
    original = valid_settings()
    changed = original.with_overrides(max_total_tokens=1000, writer_model="other")
    assert changed is not original
    assert changed.max_total_tokens == 1000
    assert changed.writer_model == "other"
    assert original.max_total_tokens == 150_000
    assert original.writer_model == "m"
    assert changed.planner_model == original.planner_model  # untouched fields carry over


def test_with_overrides_rejects_unknown_field():
    with pytest.raises(TypeError):
        valid_settings().with_overrides(not_a_setting=1)


def test_settings_is_frozen():
    s = valid_settings()
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.max_total_tokens = 1  # type: ignore[misc]


# ── serving_problems ─────────────────────────────────────────────────────


def test_valid_settings_have_no_problems():
    assert valid_settings().serving_problems() == []


def _only_problem(settings: Settings) -> str:
    problems = settings.serving_problems()
    assert len(problems) == 1, problems
    return problems[0]


def test_missing_openai_key():
    assert "OPENAI_API_KEY" in _only_problem(valid_settings(openai_api_key=""))


@pytest.mark.parametrize("var, field", ROLE_VARS.items())
def test_each_model_empty(var, field):
    assert var in _only_problem(valid_settings(**{field: ""}))


def test_token_empty():
    msg = _only_problem(valid_settings(api_auth_token=""))
    assert "API_AUTH_TOKEN" in msg and "missing" in msg


def test_token_shorter_than_16():
    msg = _only_problem(valid_settings(api_auth_token="a3f9c1e7b2d84f6"))  # 15 characters
    assert "API_AUTH_TOKEN" in msg and "16" in msg


def test_token_of_exactly_16_is_accepted():
    assert valid_settings(api_auth_token="a3f9c1e7b2d84f60").serving_problems() == []


@pytest.mark.parametrize("token", ["changeme", "CHANGEME", "placeholder", "your-token-here-please", "<api-token-goes-here>",
                                   "xxxxxxxxxxxxxxxxxxxx"])
def test_token_placeholder(token):
    msg = _only_problem(valid_settings(api_auth_token=token))
    assert "API_AUTH_TOKEN" in msg and "placeholder" in msg


@pytest.mark.parametrize("value", [3, -1])
def test_revision_attempts_out_of_range(value):
    assert "MAX_REVISION_ATTEMPTS" in _only_problem(valid_settings(max_revision_attempts=value))


@pytest.mark.parametrize("value", [0, 1, 2])
def test_revision_attempts_in_range(value):
    assert valid_settings(max_revision_attempts=value).serving_problems() == []


@pytest.mark.parametrize("value", [0.01, 0.9])
def test_writer_reserve_out_of_range(value):
    assert "WRITER_RESERVE_FRACTION" in _only_problem(valid_settings(writer_reserve_fraction=value))


@pytest.mark.parametrize("value", [0.05, 0.25, 0.6])
def test_writer_reserve_in_range(value):
    assert valid_settings(writer_reserve_fraction=value).serving_problems() == []


def test_several_problems_all_reported():
    problems = valid_settings(
        openai_api_key="",
        api_auth_token="short",
        writer_model="",
        max_revision_attempts=5,
        writer_reserve_fraction=0.9,
    ).serving_problems()
    text = "\n".join(problems)
    assert len(problems) == 5
    for var in ["OPENAI_API_KEY", "API_AUTH_TOKEN", "WRITER_MODEL", "MAX_REVISION_ATTEMPTS", "WRITER_RESERVE_FRACTION"]:
        assert var in text


def test_clean_env_from_env_lists_every_missing_piece(clean_env):
    problems = "\n".join(Settings.from_env().serving_problems())
    for var in ["API_AUTH_TOKEN", "OPENAI_API_KEY", *ROLE_VARS]:
        assert var in problems
