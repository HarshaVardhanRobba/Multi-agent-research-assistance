# Redis: run state, step snapshots, cache, locks, rate limits and the event stream.

from __future__ import annotations

import json
import secrets
import time
from typing import Any, AsyncIterator, Optional

import redis.asyncio as aioredis
from redis.exceptions import WatchError

from models import RunState, utcnow

TERMINAL_EVENTS = {"report_completed", "run_failed"}
ACTIVE_KEY = "runs:active"

def _run_key(run_id: str) -> str:
    return f"run:{run_id}"


def _snap_key(run_id: str, key: str) -> str:
    return f"run:{run_id}:snap:{key}"


def _cache_key(run_id: str, key: str) -> str:
    return f"run:{run_id}:cache:{key}"


def _lock_key(run_id: str) -> str:
    return f"lock:run:{run_id}"


def _events_key(run_id: str) -> str:
    return f"run:{run_id}:events"


def _seq_key(run_id: str) -> str:
    return f"run:{run_id}:seq"


def _channel(run_id: str) -> str:
    return f"run:{run_id}:channel"


class Store:
    def __init__(self, client: aioredis.Redis, ttl_seconds: int = 86400):
        self.r = client
        self.ttl = ttl_seconds

    @classmethod
    def from_url(cls, url: str, ttl_seconds: int = 86400) -> "Store":
        return cls(aioredis.from_url(url, decode_responses=True), ttl_seconds)

    async def ping(self) -> bool:
        return bool(await self.r.ping())

    async def aclose(self) -> None:
        await self.r.aclose()

    # ── State ───────────────────────────────────────────────────────────

    async def commit(self, run: RunState, snapshot_key: Optional[str] = None) -> None:
        """Save state, active-set membership and the step snapshot in one transaction."""
        run.updated_at = utcnow()
        data = run.model_dump_json()
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(_run_key(run.run_id), data, ex=self.ttl)
            if run.finished:
                pipe.srem(ACTIVE_KEY, run.run_id)
            else:
                pipe.sadd(ACTIVE_KEY, run.run_id)
            if snapshot_key:
                pipe.set(_snap_key(run.run_id, snapshot_key), data, ex=self.ttl)
            await pipe.execute()

    async def load(self, run_id: str) -> Optional[RunState]:
        raw = await self.r.get(_run_key(run_id))
        return RunState.model_validate_json(raw) if raw else None

    async def snapshot(self, run_id: str, key: str) -> Optional[RunState]:
        raw = await self.r.get(_snap_key(run_id, key))
        return RunState.model_validate_json(raw) if raw else None

    async def list_active(self) -> list[str]:
        return sorted(await self.r.smembers(ACTIVE_KEY))

    # ── Cache (per run, so runs never share answers) ────────────────────

    async def cache_get(self, run_id: str, key: str) -> Any:
        raw = await self.r.get(_cache_key(run_id, key))
        return json.loads(raw) if raw is not None else None

    async def cache_put(self, run_id: str, key: str, value: Any) -> None:
        await self.r.set(_cache_key(run_id, key), json.dumps(value, default=str), ex=self.ttl)

    # ── Locks ───────────────────────────────────────────────────────────

    @staticmethod
    def new_lock_token() -> str:
        return secrets.token_hex(16)

    async def acquire_lock(self, run_id: str, token: str, ttl_seconds: float) -> bool:
        """SET NX with an expiry. True only if this token now holds the lock."""
        return bool(await self.r.set(_lock_key(run_id), token, nx=True, px=int(ttl_seconds * 1000)))

    async def _if_holder(self, run_id: str, token: str, action) -> bool:
        """Run `action(pipe)` only while `token` holds the lock (WATCH/MULTI, so no Lua is needed)."""
        key = _lock_key(run_id)
        async with self.r.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                if await pipe.get(key) != token:
                    await pipe.unwatch()
                    return False
                pipe.multi()
                action(pipe, key)
                await pipe.execute()
                return True
            except WatchError:  # the lock changed hands between GET and EXEC
                return False

    async def refresh_lock(self, run_id: str, token: str, ttl_seconds: float) -> bool:
        return await self._if_holder(run_id, token, lambda pipe, key: pipe.pexpire(key, int(ttl_seconds * 1000)))

    async def release_lock(self, run_id: str, token: str) -> bool:
        return await self._if_holder(run_id, token, lambda pipe, key: pipe.delete(key))

    # ── Rate limit ──────────────────────────────────────────────────────

    async def rate_limited(self, ident: str, limit: int, window: int = 60) -> bool:
        """Fixed window counter. True means this request is over the limit."""
        key = f"rl:{ident}:{int(time.time() // window)}"
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, window + 1)
            count, _ = await pipe.execute()
        return int(count) > limit

    # ── Events ──────────────────────────────────────────────────────────

    async def emit(self, run_id: str, event_type: str, data: Optional[dict] = None) -> dict:
        seq = await self.r.incr(_seq_key(run_id))
        event = {"seq": int(seq), "type": event_type, "at": utcnow().isoformat(), "data": data or {}}
        raw = json.dumps(event, default=str)
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.rpush(_events_key(run_id), raw)
            pipe.expire(_events_key(run_id), self.ttl)
            pipe.expire(_seq_key(run_id), self.ttl)
            pipe.publish(_channel(run_id), raw)
            await pipe.execute()
        return event

    async def history(self, run_id: str, after: int = 0) -> list[dict]:
        events = [json.loads(x) for x in await self.r.lrange(_events_key(run_id), 0, -1)]
        return sorted((e for e in events if e["seq"] > after), key=lambda e: e["seq"])

    async def subscribe(self, run_id: str, after: int = 0, idle_check_seconds: float = 15.0) -> AsyncIterator[dict]:
        """Subscribe first, then replay history, then stream live. No event is lost or repeated."""
        pubsub = self.r.pubsub()
        await pubsub.subscribe(_channel(run_id))
        last = after
        try:
            for event in await self.history(run_id, after):
                last = event["seq"]
                yield event
                if event["type"] in TERMINAL_EVENTS:
                    return
            quiet_since = time.monotonic()
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg is None:
                    if time.monotonic() - quiet_since >= idle_check_seconds:
                        quiet_since = time.monotonic()
                        run = await self.load(run_id)
                        if run is None or run.finished:
                            # Finished without a terminal event reaching us: flush anything left and stop.
                            for event in await self.history(run_id, last):
                                yield event
                            return
                    continue
                quiet_since = time.monotonic()
                event = json.loads(msg["data"])
                if event["seq"] <= last:
                    continue
                last = event["seq"]
                yield event
                if event["type"] in TERMINAL_EVENTS:
                    return
        finally:
            await pubsub.unsubscribe(_channel(run_id))
            await pubsub.aclose()
