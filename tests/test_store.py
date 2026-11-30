"""Store in src/store.py.

Runs against fakeredis by default. Set REAL_REDIS_URL to also run every test
against a real Redis, for example:  REAL_REDIS_URL=redis://localhost:6379/15
That database is FLUSHED before and after each test, so point it at a throwaway one.
"""

import asyncio
import json
import os
import time

import fakeredis.aioredis
import pytest
import redis.asyncio as aioredis

from models import BudgetState, RunState, RunStatus
from store import ACTIVE_KEY, Store

REAL_REDIS_URL = os.getenv("REAL_REDIS_URL", "").strip()
WAIT = 5.0  # seconds before a stuck stream test fails instead of hanging


def make_budget() -> BudgetState:
    return BudgetState(
        max_sub_questions=5,
        max_searches_per_sub_question=3,
        max_total_searches=15,
        max_total_tokens=150_000,
        max_cost_usd=1.0,
        max_duration_seconds=240,
        max_revision_attempts=1,
        writer_reserve_fraction=0.25,
        writer_reserve_seconds=45,
    )


def make_run(run_id: str = "run-1", **kw) -> RunState:
    return RunState(run_id=run_id, question="How does Redis persist data?", budget=make_budget(), **kw)


@pytest.fixture(params=["fakeredis", "real"])
async def store(request):
    if request.param == "fakeredis":
        client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    else:
        if not REAL_REDIS_URL:
            pytest.skip("REAL_REDIS_URL not set")
        client = aioredis.from_url(REAL_REDIS_URL, decode_responses=True)
        await client.flushdb()
    s = Store(client, ttl_seconds=60)
    yield s
    if request.param == "real":
        await client.flushdb()
    await client.aclose()


async def collect(agen, limit: int = 50) -> list[dict]:
    out = []
    async for event in agen:
        out.append(event)
        if len(out) >= limit:
            break
    return out


# ── State ────────────────────────────────────────────────────────────────


async def test_commit_then_load(store):
    run = make_run(status=RunStatus.RESEARCHING, attempts=1, done_keys=["plan"])
    await store.commit(run)
    loaded = await store.load("run-1")
    assert loaded == run  # commit stamps updated_at on `run` itself, so the two still match


async def test_load_unknown_returns_none(store):
    assert await store.load("nope") is None


async def test_commit_with_snapshot(store):
    run = make_run(stage="planned")
    await store.commit(run, snapshot_key="plan")
    snap = await store.snapshot("run-1", "plan")
    assert snap == run
    assert await store.snapshot("run-1", "research:SQ-1") is None


async def test_snapshot_keeps_state_at_that_step(store):
    run = make_run(stage="planned")
    await store.commit(run, snapshot_key="plan")
    run.stage = "researched"
    await store.commit(run, snapshot_key="research")
    assert (await store.snapshot("run-1", "plan")).stage == "planned"
    assert (await store.snapshot("run-1", "research")).stage == "researched"
    assert (await store.load("run-1")).stage == "researched"


async def test_active_set_follows_status(store):
    run = make_run()
    await store.commit(run)
    assert "run-1" in await store.list_active()
    run.status = RunStatus.COMPLETED
    await store.commit(run)
    assert "run-1" not in await store.list_active()


@pytest.mark.parametrize("status", [RunStatus.COMPLETED_PARTIAL, RunStatus.FAILED])
async def test_every_terminal_status_leaves_active_set(store, status):
    run = make_run()
    await store.commit(run)
    run.status = status
    await store.commit(run)
    assert await store.list_active() == []


async def test_commit_is_one_transaction(store):
    run = make_run()
    await store.commit(run, snapshot_key="plan")
    assert await store.r.sismember(ACTIVE_KEY, "run-1")
    assert await store.r.ttl("run:run-1") > 0
    assert await store.r.ttl("run:run-1:snap:plan") > 0


# ── Cache ────────────────────────────────────────────────────────────────


async def test_cache_round_trip(store):
    value = {"hits": [{"url": "https://example.org", "score": 0.5}], "n": 1}
    await store.cache_put("run-1", "search:redis", value)
    assert await store.cache_get("run-1", "search:redis") == value


async def test_cache_is_per_run(store):
    await store.cache_put("run-1", "k", "one")
    await store.cache_put("run-2", "k", "two")
    assert await store.cache_get("run-1", "k") == "one"
    assert await store.cache_get("run-2", "k") == "two"
    assert await store.cache_get("run-3", "k") is None


async def test_cache_missing_key(store):
    assert await store.cache_get("run-1", "missing") is None


async def test_cache_falsy_values_survive(store):
    for key, value in {"zero": 0, "empty": "", "list": [], "false": False}.items():
        await store.cache_put("run-1", key, value)
        assert await store.cache_get("run-1", key) == value


# ── Locks ────────────────────────────────────────────────────────────────


async def test_second_acquire_fails(store):
    assert await store.acquire_lock("run-1", "token-a", 30) is True
    assert await store.acquire_lock("run-1", "token-b", 30) is False


async def test_wrong_token_cannot_refresh_or_release(store):
    await store.acquire_lock("run-1", "token-a", 30)
    assert await store.refresh_lock("run-1", "token-b", 30) is False
    assert await store.release_lock("run-1", "token-b") is False
    assert await store.acquire_lock("run-1", "token-b", 30) is False  # still held by token-a
    assert await store.r.get("lock:run:run-1") == "token-a"


async def test_right_token_refreshes_and_releases(store):
    await store.acquire_lock("run-1", "token-a", 5)
    assert await store.refresh_lock("run-1", "token-a", 60) is True
    assert await store.r.pttl("lock:run:run-1") > 5_000
    assert await store.release_lock("run-1", "token-a") is True
    assert await store.acquire_lock("run-1", "token-b", 30) is True


async def test_refresh_and_release_of_free_lock_fail(store):
    assert await store.refresh_lock("run-1", "token-a", 30) is False
    assert await store.release_lock("run-1", "token-a") is False


async def test_locks_are_per_run(store):
    assert await store.acquire_lock("run-1", "token-a", 30) is True
    assert await store.acquire_lock("run-2", "token-b", 30) is True


async def test_expired_lock_can_be_taken(store):
    assert await store.acquire_lock("run-1", "token-a", 1) is True
    await asyncio.sleep(1.2)
    assert await store.acquire_lock("run-1", "token-b", 30) is True
    assert await store.refresh_lock("run-1", "token-a", 30) is False  # the old holder lost it


def test_new_lock_tokens_are_unique():
    assert len({Store.new_lock_token() for _ in range(100)}) == 100


# ── Rate limit ───────────────────────────────────────────────────────────


async def _start_of_window(window: int = 1) -> None:
    """Wait until just after a window boundary so a test never straddles two windows."""
    await asyncio.sleep(window - (time.time() % window) + 0.02)


async def test_rate_limit_allows_limit_then_blocks(store):
    await _start_of_window()
    results = [await store.rate_limited("ip-1", 3, window=1) for _ in range(4)]
    assert results == [False, False, False, True]


async def test_rate_limit_is_per_ident(store):
    await _start_of_window()
    for _ in range(3):
        await store.rate_limited("ip-1", 2, window=1)
    assert await store.rate_limited("ip-1", 2, window=1) is True
    assert await store.rate_limited("ip-2", 2, window=1) is False


async def test_rate_limit_resets_after_window(store):
    await _start_of_window()
    for _ in range(3):
        await store.rate_limited("ip-1", 2, window=1)
    assert await store.rate_limited("ip-1", 2, window=1) is True
    await _start_of_window()
    assert await store.rate_limited("ip-1", 2, window=1) is False


# ── Events ───────────────────────────────────────────────────────────────


async def test_emit_numbers_events_in_order(store):
    events = [await store.emit("run-1", t, {"i": i}) for i, t in enumerate(["started", "planned", "searching"])]
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert [e["type"] for e in events] == ["started", "planned", "searching"]
    assert events[0]["data"] == {"i": 0}


async def test_numbering_is_per_run(store):
    await store.emit("run-1", "a")
    await store.emit("run-1", "b")
    first_other = await store.emit("run-2", "a")
    assert first_other["seq"] == 1
    assert (await store.emit("run-1", "c"))["seq"] == 3


async def test_history_in_order(store):
    for t in ["a", "b", "c", "d"]:
        await store.emit("run-1", t)
    assert [e["type"] for e in await store.history("run-1")] == ["a", "b", "c", "d"]
    assert [e["seq"] for e in await store.history("run-1", after=2)] == [3, 4]
    assert await store.history("run-1", after=4) == []
    assert await store.history("unknown-run") == []


# ── subscribe ────────────────────────────────────────────────────────────


async def test_subscribe_replays_then_streams_live(store):
    await store.emit("run-1", "started")
    await store.emit("run-1", "planned")

    stream = store.subscribe("run-1")
    first = await asyncio.wait_for(anext(stream), WAIT)  # by now the subscription is open
    assert (first["seq"], first["type"]) == (1, "started")

    await store.emit("run-1", "searching")
    await store.emit("run-1", "report_completed")
    await store.emit("run-1", "after_end")  # must not be delivered

    rest = await asyncio.wait_for(collect(stream), WAIT)
    seqs = [first["seq"]] + [e["seq"] for e in rest]
    assert seqs == [1, 2, 3, 4]  # no gaps, no duplicates, stops at the terminal event
    assert rest[-1]["type"] == "report_completed"


async def test_subscribe_skips_already_seen_numbers(store):
    old = await store.emit("run-1", "started")
    stream = store.subscribe("run-1")
    assert (await asyncio.wait_for(anext(stream), WAIT))["seq"] == 1

    await store.r.publish("run:run-1:channel", json.dumps(old))  # a stale repeat of event 1
    await store.emit("run-1", "run_failed")

    rest = await asyncio.wait_for(collect(stream), WAIT)
    assert [e["seq"] for e in rest] == [2]


async def test_subscribe_ends_on_run_failed(store):
    stream = store.subscribe("run-1")
    task = asyncio.ensure_future(asyncio.wait_for(collect(stream), WAIT))
    await asyncio.sleep(0.3)  # let the subscriber connect before live events
    await store.emit("run-1", "started")
    await store.emit("run-1", "run_failed")
    await store.emit("run-1", "ignored")
    events = await task
    assert [e["type"] for e in events] == ["started", "run_failed"]


async def test_subscribe_to_finished_run_replays_and_ends(store):
    for t in ["started", "planned", "report_completed"]:
        await store.emit("run-1", t)
    events = await asyncio.wait_for(collect(store.subscribe("run-1")), WAIT)
    assert [e["type"] for e in events] == ["started", "planned", "report_completed"]


async def test_subscribe_after_skips_earlier_history(store):
    for t in ["a", "b", "c", "run_failed"]:
        await store.emit("run-1", t)
    events = await asyncio.wait_for(collect(store.subscribe("run-1", after=2)), WAIT)
    assert [e["seq"] for e in events] == [3, 4]


async def test_subscribe_stops_when_run_finished_without_terminal_event(store):
    run = make_run(status=RunStatus.FAILED)
    await store.commit(run)
    await store.emit("run-1", "started")
    events = await asyncio.wait_for(collect(store.subscribe("run-1", idle_check_seconds=0.5)), WAIT)
    assert [e["type"] for e in events] == ["started"]
