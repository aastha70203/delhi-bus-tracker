"""Transport between the feed poller and the processing pipeline.

LocalBus  – in-process, zero dependencies (single-node deployments, tests).
RedisBus  – Redis pub/sub, so one poller can feed any number of web replicas.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

import orjson

from .models import Vehicle

log = logging.getLogger(__name__)
Handler = Callable[[list[Vehicle]], Awaitable[None] | None]
CHANNEL = "bustracker:vehicles"


class LocalBus:
    def __init__(self) -> None:
        self._handlers: list[Handler] = []

    def subscribe(self, handler: Handler) -> None:
        self._handlers.append(handler)

    async def publish(self, vehicles: list[Vehicle]) -> None:
        for h in self._handlers:
            r = h(vehicles)
            if asyncio.iscoroutine(r):
                await r

    async def start(self) -> None: ...
    async def stop(self) -> None: ...


class RedisBus(LocalBus):
    """Publishes to Redis *and* delivers to local handlers via the Redis subscription, so
    every replica (including the poller's own) processes the identical stream."""

    def __init__(self, url: str, client=None):
        import redis.asyncio as redis

        self._r = client or redis.from_url(url)
        self._task: asyncio.Task | None = None
        super().__init__()

    async def publish(self, vehicles: list[Vehicle]) -> None:
        await self._r.publish(CHANNEL, orjson.dumps([v.to_bus() for v in vehicles]))

    async def start(self) -> None:
        self._task = asyncio.create_task(self._consume())

    async def _consume(self) -> None:
        backoff = 1.0
        while True:
            try:
                ps = self._r.pubsub()
                await ps.subscribe(CHANNEL)
                backoff = 1.0
                async for msg in ps.listen():
                    if msg["type"] != "message":
                        continue
                    batch = [Vehicle.from_bus(r) for r in orjson.loads(msg["data"])]
                    for h in self._handlers:
                        r = h(batch)
                        if asyncio.iscoroutine(r):
                            await r
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("redis consumer error; retrying in %.0fs", backoff)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._r.aclose()


def make_bus(redis_url: str | None) -> LocalBus:
    return RedisBus(redis_url) if redis_url else LocalBus()
