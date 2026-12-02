# Every model call goes through the self-healing LLM gateway. No provider key or SDK client lives here.
#
# The gateway is OpenAI-compatible. Clients name a request CLASS ("fast" | "smart" | "bulk"), never a real
# model; the gateway picks the provider, retries and fails over. That is why max_retries=0 below.

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, Literal, Optional, TypeVar

import httpx
import openai
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from budget import BudgetService
from config import Settings
from models import BudgetState

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
RequestClass = Literal["fast", "smart", "bulk"]
LLMStatus = Literal["ok", "invalid_output", "gateway_unavailable", "bad_request", "error"]

GATEWAY_TIMEOUT_SECONDS = 120
MAX_RETRY_AFTER_SECONDS = 30.0  # never wait longer than this on a 503, whatever the gateway says

# Which gateway provider served each recent call, read from the X-Gateway-Provider response header.
PROVIDER_LOG: deque[dict[str, Any]] = deque(maxlen=2000)


# ── httpx event hooks ────────────────────────────────────────────────────


def _set_request_id(request: httpx.Request) -> None:
    request.headers["X-Request-Id"] = str(uuid.uuid4())  # a fresh id for every request, retries included


async def _set_request_id_async(request: httpx.Request) -> None:
    _set_request_id(request)


def _record_provider(response: httpx.Response) -> None:
    req = response.request
    entry = {
        "feature": req.headers.get("X-Feature"),
        "run_id": req.headers.get("X-Run-Id"),
        "request_id": req.headers.get("X-Request-Id"),
        "status": response.status_code,
        "provider": response.headers.get("X-Gateway-Provider"),
        "model": response.headers.get("X-Gateway-Model"),
        "cost_usd": response.headers.get("X-Gateway-Cost-USD"),
    }
    if entry["provider"]:
        PROVIDER_LOG.append(entry)
        log.info("gateway call feature=%s provider=%s request_id=%s", entry["feature"], entry["provider"],
                 entry["request_id"])
    elif response.status_code == 400:
        log.error("gateway 400 (a bug in this client) feature=%s request_id=%s url=%s",
                  entry["feature"], entry["request_id"], req.url)


async def _record_provider_async(response: httpx.Response) -> None:
    _record_provider(response)


_sync_client: Optional[httpx.Client] = None
_async_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()


def gateway_http_client() -> httpx.Client:
    global _sync_client
    if _sync_client is None or _sync_client.is_closed:
        _sync_client = httpx.Client(
            timeout=GATEWAY_TIMEOUT_SECONDS,
            event_hooks={"request": [_set_request_id], "response": [_record_provider]},
        )
    return _sync_client


def gateway_async_client() -> httpx.AsyncClient:
    """One pooled async client per event loop (a pool cannot be shared across loops)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # built outside a loop: give it its own client
        return _new_async_client()
    client = _async_clients.get(loop)
    if client is None or client.is_closed:
        client = _async_clients[loop] = _new_async_client()
    return client


def _new_async_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=GATEWAY_TIMEOUT_SECONDS,
        event_hooks={"request": [_set_request_id_async], "response": [_record_provider_async]},
    )


def gateway_settings() -> tuple[str, str]:
    url = os.getenv("GATEWAY_URL", "").strip().rstrip("/")
    key = os.getenv("GATEWAY_KEY", "").strip()
    if not url:
        raise RuntimeError("GATEWAY_URL is not set")
    return url, key


# ── The one constructor ──────────────────────────────────────────────────


def make_llm(feature: str, run_id: str, request_class: str = "smart", **kwargs) -> ChatOpenAI:
    """A ChatOpenAI that talks only to the gateway.

    feature        -> X-Feature (which agent is calling; the gateway attributes spend to it)
    run_id         -> X-Run-Id (per-run cost, read back from GET /usage/{run_id})
    request_class  -> model: "fast" | "smart" | "bulk"
    Every request gets a fresh X-Request-Id from the httpx request hook.
    """
    url, key = gateway_settings()
    return ChatOpenAI(
        base_url=url,
        api_key=key,
        model=request_class,
        max_retries=0,  # the gateway owns retries and failover
        timeout=GATEWAY_TIMEOUT_SECONDS,
        default_headers={"X-Feature": feature, "X-Run-Id": run_id},
        http_client=gateway_http_client(),
        http_async_client=gateway_async_client(),
        include_response_headers=True,  # so each result can report its provider and cost
        **kwargs,
    )


async def fetch_usage(run_id: str, feature: str = "budget-check") -> Optional[dict]:
    """GET {GATEWAY_URL}/usage/{run_id}. None when the gateway has no usage for the run yet (404)."""
    url, key = gateway_settings()
    resp = await gateway_async_client().get(
        f"{url}/usage/{run_id}", headers={"Authorization": f"Bearer {key}", "X-Feature": feature}
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


# ── Structured calls ─────────────────────────────────────────────────────


@dataclass
class LLMResult(Generic[T]):
    parsed: Optional[T]
    feature: str
    request_class: str
    status: LLMStatus = "ok"
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0  # as reported by the gateway (X-Gateway-Cost-USD)
    attempts: int = 0  # calls that reached the gateway
    latency_ms: float = 0.0
    error: Optional[str] = None
    retry_after: Optional[float] = None  # from a 503
    providers: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.parsed is not None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def model(self) -> str:  # kept for the trace: the class is what the client chose
        return self.request_class


def _retry_after(exc: openai.APIStatusError) -> float:
    try:
        return float(exc.response.headers.get("Retry-After", "10"))
    except (TypeError, ValueError):
        return 10.0


def _request_id(exc: openai.APIStatusError) -> str:
    return exc.response.headers.get("X-Request-Id") or exc.response.request.headers.get("X-Request-Id", "?")


class LLM:
    """Structured calls through the gateway, charged to the run budget, never raising."""

    def __init__(
        self,
        settings: Settings,
        budget: BudgetService,
        factory: Callable[..., ChatOpenAI] = make_llm,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.settings = settings
        self.budget = budget
        self.factory = factory
        self.sleep = sleep

    async def structured(
        self,
        system: str,
        user: str,
        schema: type[T],
        *,
        feature: str,
        run_id: str,
        request_class: str,
        max_tokens: int,
        budget: Optional[BudgetState] = None,
    ) -> LLMResult[T]:
        """One structured call with method="function_calling", validated against `schema`.

        - Invalid output: one repair attempt that includes the error text.
        - 503 (all providers degraded): wait Retry-After (capped), try once more, then status gateway_unavailable.
        - 400: a bug in this client; logged with the request id, status bad_request.
        Tokens and gateway cost from every attempt are charged to `budget`, success or not.
        """
        result: LLMResult[T] = LLMResult(parsed=None, feature=feature, request_class=request_class)
        started = time.perf_counter()
        prompt = user
        retried_503 = False
        try:
            llm = self.factory(feature, run_id, request_class, max_tokens=max_tokens)
            runnable = llm.with_structured_output(schema, method="function_calling", include_raw=True)
            attempt = 0
            while attempt < 2:
                try:
                    out = await runnable.ainvoke([("system", system), ("human", prompt)])
                except openai.APIStatusError as exc:
                    if exc.status_code == 503 and not retried_503:
                        retried_503 = True
                        result.retry_after = _retry_after(exc)
                        await self.sleep(min(result.retry_after, MAX_RETRY_AFTER_SECONDS))
                        continue  # the retry does not use up the repair attempt
                    raise
                attempt += 1
                result.attempts += 1
                self._add_usage(result, out.get("raw"))
                if out.get("parsed") is not None and out.get("parsing_error") is None:
                    result.parsed = out["parsed"]
                    result.status, result.error = "ok", None
                    break
                problem = str(out.get("parsing_error") or "the model did not call the function")[:1500]
                result.status = "invalid_output"
                result.error = problem if attempt == 1 else f"output invalid after retry: {problem}"
                prompt = (
                    f"{user}\n\nYour previous answer was rejected.\nError:\n{problem}\n\n"
                    f"Call {schema.__name__} again with corrected arguments."
                )
        except openai.APIStatusError as exc:
            if exc.status_code == 503:
                result.status = "gateway_unavailable"
                result.retry_after = _retry_after(exc)
                result.error = f"gateway 503: all providers degraded (retried once after {result.retry_after:g}s)"
            elif exc.status_code == 400:
                rid = _request_id(exc)
                log.error("gateway 400 for feature=%s run=%s request_id=%s: %s", feature, run_id, rid, exc)
                result.status = "bad_request"
                result.error = f"gateway 400 (request_id {rid}): {exc}"[:500]
            else:
                result.status = "error"
                result.error = f"gateway {exc.status_code}: {exc}"[:500]
        except Exception as exc:  # connection errors, timeouts: report, do not raise
            result.status = "error"
            result.error = f"{type(exc).__name__}: {exc}"[:500]
        finally:
            result.latency_ms = (time.perf_counter() - started) * 1000
            if budget is not None:
                self.budget.record_llm(budget, request_class, result.input_tokens, result.output_tokens,
                                       cost_usd=result.cost_usd)
        return result

    @staticmethod
    def _add_usage(result: LLMResult, raw: Any) -> None:
        if raw is None:
            return
        usage = getattr(raw, "usage_metadata", None) or {}
        result.input_tokens += int(usage.get("input_tokens", 0) or 0)
        result.output_tokens += int(usage.get("output_tokens", 0) or 0)
        headers = (getattr(raw, "response_metadata", None) or {}).get("headers") or {}
        headers = {str(k).lower(): v for k, v in dict(headers).items()}
        try:
            result.cost_usd += float(headers.get("x-gateway-cost-usd", 0) or 0)
        except ValueError:
            pass
        if headers.get("x-gateway-provider"):
            result.providers.append(headers["x-gateway-provider"])
