# One way to call the model: a forced function call validated by Pydantic, with usage charged to the budget.

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Generic, Optional, TypeVar

import openai
from openai import AsyncOpenAI
from pydantic import BaseModel, ValidationError
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from budget import BudgetService
from config import Settings
from models import BudgetState

T = TypeVar("T", bound=BaseModel)

TRANSIENT_ERRORS = (
    openai.APIConnectionError,  # also covers APITimeoutError
    openai.RateLimitError,
    openai.InternalServerError,
)


def is_transient(exc: BaseException) -> bool:
    """Connection problems, timeouts, rate limits and 5xx are worth retrying. Nothing else is."""
    if isinstance(exc, TRANSIENT_ERRORS):
        return True
    return isinstance(exc, openai.APIStatusError) and exc.status_code >= 500


@dataclass
class LLMResult(Generic[T]):
    parsed: Optional[T]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    attempts: int = 0  # validation attempts that reached the model (1 or 2)
    latency_ms: float = 0.0
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.parsed is not None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def function_tool(schema: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": schema.__name__,
            "description": (schema.__doc__ or f"Return a {schema.__name__}.").strip(),
            "parameters": schema.model_json_schema(),
        },
    }


class LLM:
    def __init__(
        self,
        settings: Settings,
        budget: BudgetService,
        client: Optional[Any] = None,
        transient_attempts: int = 3,
        wait_seconds: float = 1.0,
    ):
        self.settings = settings
        self.budget = budget
        self.client = client if client is not None else AsyncOpenAI(api_key=settings.openai_api_key, timeout=60.0)
        self.transient_attempts = transient_attempts
        self.wait_seconds = wait_seconds

    async def _create(self, **kwargs) -> Any:
        """One chat completion, retried only on transient errors."""
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(is_transient),
            stop=stop_after_attempt(self.transient_attempts),
            wait=wait_exponential(multiplier=self.wait_seconds, max=8 * max(self.wait_seconds, 0.001)),
            reraise=True,
        ):
            with attempt:
                return await self.client.chat.completions.create(**kwargs)
        raise RuntimeError("unreachable")  # pragma: no cover

    async def structured(
        self,
        system: str,
        user: str,
        schema: type[T],
        model: str,
        max_tokens: int,
        budget: Optional[BudgetState] = None,
    ) -> LLMResult[T]:
        """Force a call to `schema` as a function, validate it, retry once with the error if it is invalid.

        Never raises for bad output or API errors: the result carries `error` instead.
        Tokens from every attempt are charged to `budget`, success or not.
        """
        result: LLMResult[T] = LLMResult(parsed=None, model=model)
        if not model:
            result.error = "no model configured for this role"
            return result

        tool = function_tool(schema)
        started = time.perf_counter()
        prompt = user
        try:
            for attempt in (1, 2):
                kwargs: dict[str, Any] = dict(
                    model=model,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                    tools=[tool],
                    tool_choice={"type": "function", "function": {"name": schema.__name__}},
                    max_completion_tokens=max_tokens,
                )
                if self.settings.reasoning_effort:
                    kwargs["reasoning_effort"] = self.settings.reasoning_effort
                response = await self._create(**kwargs)
                result.attempts = attempt

                usage = getattr(response, "usage", None)
                if usage is not None:
                    result.input_tokens += usage.prompt_tokens or 0
                    result.output_tokens += usage.completion_tokens or 0

                raw, problem = self._arguments(response)
                if problem is None:
                    try:
                        result.parsed = schema.model_validate(json.loads(raw))
                        result.error = None
                        break
                    except json.JSONDecodeError as exc:
                        problem = f"arguments were not valid JSON: {exc}"
                    except ValidationError as exc:
                        problem = f"arguments did not match the schema:\n{exc}"
                result.error = problem if attempt == 1 else f"output invalid after retry: {problem}"
                prompt = (
                    f"{user}\n\nYour previous answer was rejected.\nError:\n{problem}\n"
                    f"Previous arguments:\n{(raw or '')[:2000]}\n\n"
                    f"Call {schema.__name__} again with corrected arguments."
                )
        except Exception as exc:  # API failures after retries: report, do not raise
            result.error = f"{type(exc).__name__}: {exc}"[:500]
        finally:
            result.latency_ms = (time.perf_counter() - started) * 1000
            if budget is not None:
                result.cost_usd = self.budget.record_llm(budget, model, result.input_tokens, result.output_tokens)
            else:
                result.cost_usd = self.budget.pricing.cost(model, result.input_tokens, result.output_tokens)
        return result

    @staticmethod
    def _arguments(response: Any) -> tuple[str, Optional[str]]:
        """Return (raw arguments, problem). problem is None when arguments were found."""
        try:
            choice = response.choices[0]
        except (AttributeError, IndexError, TypeError):
            return "", "the response had no choices"
        message = choice.message
        calls = getattr(message, "tool_calls", None) or []
        if calls:
            return calls[0].function.arguments or "", None
        if getattr(choice, "finish_reason", None) == "length":
            return message.content or "", "the answer was cut off at max_completion_tokens before the function call"
        return message.content or "", "the model did not call the function"
