"""LLM.structured in src/llm.py: forced function call, one repair attempt, transient retries, budget charging."""

import httpx
import openai
import pytest
from pydantic import BaseModel

from budget import BudgetService
from fakes import FakeOpenAI, make_settings, tool_response
from llm import LLM, function_tool, is_transient


class Answer(BaseModel):
    """A city."""

    city: str
    population: int


def make_llm(script):
    settings = make_settings()
    budgets = BudgetService(settings)
    fake = FakeOpenAI({"Answer": script})
    return LLM(settings, budgets, client=fake, wait_seconds=0.001), budgets, fake


def _req():
    return httpx.Request("POST", "https://api.example/v1/chat/completions")


def _status(code: int):
    return httpx.Response(code, request=_req())


async def test_forced_function_call_and_limits():
    llm, budgets, fake = make_llm([tool_response({"city": "Paris", "population": 2})])
    res = await llm.structured("sys", "user", Answer, "m", 321, budgets.new_budget())
    assert res.ok and res.parsed == Answer(city="Paris", population=2)
    req = fake.requests[0]
    assert req["tool_choice"] == {"type": "function", "function": {"name": "Answer"}}
    assert req["tools"][0]["function"]["parameters"] == Answer.model_json_schema()
    assert req["max_completion_tokens"] == 321
    assert "max_tokens" not in req
    assert res.attempts == 1


async def test_invalid_output_gets_one_retry_with_the_error():
    llm, budgets, fake = make_llm([tool_response(None, raw='{"city": "Paris"}'),
                                   tool_response({"city": "Paris", "population": 2})])
    b = budgets.new_budget()
    res = await llm.structured("sys", "user", Answer, "m", 100, b)
    assert res.ok and res.attempts == 2
    retry_prompt = fake.requests[1]["messages"][1]["content"]
    assert "rejected" in retry_prompt and "population" in retry_prompt
    assert (b.input_tokens, b.output_tokens) == (200, 100)  # both attempts charged


async def test_two_failures_return_error_and_still_charge():
    llm, budgets, fake = make_llm([tool_response(None, raw="{not json"), tool_response(None, raw='{"x": 1}')])
    b = budgets.new_budget()
    res = await llm.structured("sys", "user", Answer, "m", 100, b)
    assert res.parsed is None
    assert res.error.startswith("output invalid after retry")
    assert len(fake.calls) == 2
    assert b.total_tokens == 300
    assert b.cost_usd == pytest.approx(res.cost_usd) and res.cost_usd > 0


async def test_cut_off_answer_is_reported():
    cut = tool_response(None)
    cut.choices[0].message.tool_calls = []
    cut.choices[0].finish_reason = "length"
    llm, budgets, _ = make_llm([cut, cut])
    res = await llm.structured("sys", "user", Answer, "m", 100, budgets.new_budget())
    assert res.parsed is None and "cut off" in res.error


@pytest.mark.parametrize(
    "exc",
    [
        openai.APIConnectionError(request=_req()),
        openai.APITimeoutError(request=_req()),
        openai.RateLimitError("slow down", response=_status(429), body=None),
        openai.InternalServerError("boom", response=_status(500), body=None),
    ],
    ids=["connection", "timeout", "rate_limit", "5xx"],
)
async def test_transient_errors_are_retried(exc):
    llm, budgets, fake = make_llm([exc, tool_response({"city": "Rome", "population": 3})])
    res = await llm.structured("sys", "user", Answer, "m", 100, budgets.new_budget())
    assert res.ok and len(fake.calls) == 2


@pytest.mark.parametrize(
    "exc",
    [
        openai.AuthenticationError("bad key", response=_status(401), body=None),
        openai.BadRequestError("unsupported parameter", response=_status(400), body=None),
    ],
    ids=["auth", "bad_request"],
)
async def test_permanent_errors_are_not_retried(exc):
    llm, budgets, fake = make_llm([exc])
    res = await llm.structured("sys", "user", Answer, "m", 100, budgets.new_budget())
    assert res.parsed is None and type(exc).__name__ in res.error
    assert len(fake.calls) == 1


async def test_transient_retries_give_up():
    llm, budgets, fake = make_llm([openai.APIConnectionError(request=_req())] * 3)
    res = await llm.structured("sys", "user", Answer, "m", 100, budgets.new_budget())
    assert res.parsed is None and len(fake.calls) == 3


async def test_no_model_configured():
    llm, budgets, fake = make_llm([])
    res = await llm.structured("sys", "user", Answer, "", 100, budgets.new_budget())
    assert res.parsed is None and "no model" in res.error and fake.calls == []


async def test_reasoning_effort_passed_only_when_set():
    settings = make_settings(reasoning_effort="low")
    fake = FakeOpenAI({"Answer": [tool_response({"city": "Oslo", "population": 1})]})
    await LLM(settings, BudgetService(settings), client=fake).structured("s", "u", Answer, "m", 50)
    assert fake.requests[0]["reasoning_effort"] == "low"


def test_is_transient_classification():
    assert is_transient(openai.APIConnectionError(request=_req()))
    assert not is_transient(ValueError("x"))
    assert function_tool(Answer)["function"]["name"] == "Answer"
