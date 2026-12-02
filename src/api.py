# HTTP API: start research runs, read their state and trace, stream their events.

import asyncio
import hashlib
import json
import logging
import secrets
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from config import Settings
from graph import RUN_ID_PATTERN, Orchestrator, build_services
from models import RunState

log = logging.getLogger(__name__)

RunId = Annotated[str, Path(pattern=RUN_ID_PATTERN, description="run_ followed by 12 hex characters")]


class BudgetOverrides(BaseModel):
    """Optional lower limits for one run. Values above the server's limits are ignored."""

    model_config = ConfigDict(extra="forbid")

    max_sub_questions: Optional[int] = Field(None, ge=1)
    max_searches_per_sub_question: Optional[int] = Field(None, ge=1)
    max_total_searches: Optional[int] = Field(None, ge=1)
    max_total_tokens: Optional[int] = Field(None, ge=1000)
    max_cost_usd: Optional[float] = Field(None, gt=0)
    max_duration_seconds: Optional[float] = Field(None, ge=10)
    max_revision_attempts: Optional[int] = Field(None, ge=0)
    max_run_cost_usd: Optional[float] = Field(None, gt=0)


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=10, max_length=2000)
    budget_overrides: Optional[BudgetOverrides] = Field(
        None, validation_alias=AliasChoices("budget_overrides", "budget")
    )


def _summary(run: RunState) -> dict[str, Any]:
    b = run.budget
    return {
        "run_id": run.run_id,
        "question": run.question,
        "status": run.status.value,
        "stage": run.stage,
        "finished": run.finished,
        "attempts": run.attempts,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
        "error": run.error,
        "plan": run.plan.model_dump(mode="json") if run.plan else None,
        "sub_questions": {k: v.value for k, v in run.sq_status.items()},
        "counts": {"findings": len(run.findings), "sources": len(run.sources), "decisions": len(run.decisions)},
        "budget": {
            "tokens_used": b.total_tokens,
            "max_total_tokens": b.max_total_tokens,
            "cost_usd": round(b.cost_usd, 6),
            "max_cost_usd": b.max_cost_usd,
            "cost_cap_active": b.cost_cap_active,
            "searches_used": b.searches_used,
            "max_total_searches": b.max_total_searches,
            "active_seconds": round(b.active_seconds, 1),
            "max_duration_seconds": b.max_duration_seconds,
            "exceeded_reason": b.exceeded_reason,
            # The run's real spend, as the LLM gateway reports it (GET /v1/usage/{run_id}).
            "gateway_cost_usd": round(b.gateway_cost_usd, 6),
            "max_run_cost_usd": b.max_run_cost_usd,
            "gateway_calls": b.gateway_calls,
            "gateway_failovers": b.gateway_failovers,
        },
        "report": run.report.model_dump(mode="json") if run.report else None,
    }


def create_app(
    settings: Settings,
    orchestrator: Optional[Orchestrator] = None,
    start_background: bool = True,
) -> FastAPI:
    problems = settings.serving_problems()
    if problems:
        raise RuntimeError("Cannot start the API. Fix these in .env:\n- " + "\n- ".join(problems))

    orch = orchestrator or Orchestrator(build_services(settings))
    store = orch.store
    expected = settings.api_auth_token.encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sweeper = None
        if start_background:
            try:
                resumed = await orch.recover()
                if resumed:
                    log.info("resumed %d unfinished run(s)", len(resumed))
            except Exception:
                log.exception("startup recovery failed; the sweeper will retry")
            sweeper = asyncio.create_task(orch.sweep_forever(settings.sweep_interval_seconds))
        try:
            yield
        finally:
            if sweeper:
                sweeper.cancel()
                with suppress(asyncio.CancelledError):
                    await sweeper

    app = FastAPI(title="Multi-agent Research Assistant", version="0.1.0", lifespan=lifespan)
    app.state.orchestrator = orch

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "internal server error"})

    bearer = HTTPBearer(auto_error=False)

    async def require_token(
        creds: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer)],
    ) -> str:
        given = (creds.credentials if creds else "").encode()
        if not secrets.compare_digest(given, expected):
            raise HTTPException(status_code=401, detail="missing or invalid bearer token",
                                headers={"WWW-Authenticate": "Bearer"})
        return hashlib.sha256(given).hexdigest()[:16]  # who is calling, without keeping the token

    async def rate_limit(request: Request, caller: Annotated[str, Depends(require_token)]) -> None:
        ident = f"{caller}:{request.client.host if request.client else 'unknown'}"
        if await store.rate_limited(ident, settings.rate_limit_per_minute, 60):
            raise HTTPException(status_code=429, detail="rate limit exceeded, try again in a minute",
                                headers={"Retry-After": "60"})

    guarded = [Depends(rate_limit)]

    async def load_or_404(run_id: str) -> RunState:
        run = await store.load(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        return run

    @app.get("/health")
    async def health() -> JSONResponse:
        try:
            redis_ok = await store.ping()
        except Exception:
            redis_ok = False
        body = {
            "status": "ok" if redis_ok else "degraded",
            "redis": "connected" if redis_ok else "unreachable",
            "cost_cap_active": True,  # MAX_RUN_COST_USD, checked against the gateway after every agent step
            "llm_gateway": settings.gateway_url,
            "graphrag": bool(settings.graphrag_url),
        }
        return JSONResponse(status_code=200 if redis_ok else 503, content=body)

    @app.post("/research", status_code=202, dependencies=guarded)
    async def start_research(body: ResearchRequest) -> dict[str, Any]:
        overrides = body.budget_overrides.model_dump(exclude_none=True) if body.budget_overrides else None
        run = await orch.create_run(body.question.strip(), overrides)  # commits and emits run_queued
        task = orch.schedule(run.run_id)
        task.set_name(f"exec:{run.run_id}")
        return {
            "run_id": run.run_id,
            "status": run.status.value,
            "links": {
                "self": f"/research/{run.run_id}",
                "trace": f"/research/{run.run_id}/trace",
                "events": f"/research/{run.run_id}/events",
            },
        }

    @app.get("/research/{run_id}", dependencies=guarded)
    async def get_research(run_id: RunId) -> dict[str, Any]:
        return _summary(await load_or_404(run_id))

    @app.get("/research/{run_id}/trace", dependencies=guarded)
    async def get_trace(run_id: RunId) -> dict[str, Any]:
        run = await load_or_404(run_id)
        return {
            "run_id": run.run_id,
            "status": run.status.value,
            "steps": [t.model_dump(mode="json") for t in run.trace],
            "decisions": [d.model_dump(mode="json") for d in run.decisions],
            "sources": [s.model_dump(mode="json") for s in run.sources],
            "findings": [f.model_dump(mode="json") for f in run.findings],
        }

    @app.get("/research/{run_id}/events", dependencies=guarded)
    async def stream_events(
        run_id: RunId,
        after: Annotated[int, Query(ge=0)] = 0,
        last_event_id: Annotated[Optional[str], Header()] = None,
    ) -> EventSourceResponse:
        await load_or_404(run_id)
        if last_event_id and last_event_id.isdigit():  # browsers send this when they reconnect
            after = max(after, int(last_event_id))

        async def events():
            async for event in store.subscribe(run_id, after=after):
                yield ServerSentEvent(data=json.dumps(event, default=str), event=event["type"], id=str(event["seq"]))

        return EventSourceResponse(events(), ping=15)

    return app


def app_factory() -> FastAPI:
    """For uvicorn: uvicorn api:app_factory --factory"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app(Settings.from_env())
