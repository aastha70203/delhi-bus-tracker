"""GTFS-realtime VehiclePositions client for the Delhi Open Transit Data portal."""

from __future__ import annotations

import asyncio
import logging
import random
import time

import httpx
from google.transit import gtfs_realtime_pb2

from . import metrics as M
from .bus import LocalBus
from .models import Vehicle

log = logging.getLogger(__name__)


def _to_seconds(ts: int) -> int:
    """GTFS-rt says seconds, but some feeds send milliseconds."""
    return ts // 1000 if ts > 10**11 else ts


def parse_vehicle_positions(content: bytes) -> list[Vehicle]:
    """Decode a GTFS-rt FeedMessage into Vehicles. Malformed entities are skipped."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(content)
    header_ts = feed.header.timestamp or int(time.time())
    out: list[Vehicle] = []
    for ent in feed.entity:
        if not ent.HasField("vehicle"):
            continue
        vp = ent.vehicle
        if not vp.HasField("position"):
            continue
        pos = vp.position
        if pos.latitude == 0 and pos.longitude == 0:
            continue
        vid = vp.vehicle.id or vp.vehicle.label or ent.id
        if not vid:
            continue
        out.append(
            Vehicle(
                id=vid,
                lat=pos.latitude,
                lon=pos.longitude,
                ts=_to_seconds(int(vp.timestamp) or header_ts),
                trip_id=vp.trip.trip_id or None,
                route_id=vp.trip.route_id or None,
                bearing=pos.bearing if pos.HasField("bearing") else None,
                speed=pos.speed if pos.HasField("speed") else None,
            )
        )
    return out


class FeedClient:
    def __init__(
        self,
        url: str,
        api_key: str | None,
        timeout_s: float = 15.0,
        ts_offset_s: int = 0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = url
        self.ts_offset_s = ts_offset_s
        # Delhi Transport Stack authenticates with an `x-api-key` header. The legacy
        # otd.delhi.gov.in endpoint used `?key=`, so keep that for that host only.
        headers = {"User-Agent": "bustracker/1.0"}
        self.params: dict[str, str] = {}
        if api_key:
            headers["x-api-key"] = api_key
            if "otd.delhi.gov.in" in url and "key=" not in url:
                self.params = {"key": api_key}
        self._http = httpx.AsyncClient(timeout=timeout_s, headers=headers, transport=transport)

    async def fetch(self) -> list[Vehicle]:
        # NB: params={} would wipe the URL's own query string (httpx), so pass None when empty.
        r = await self._http.get(self.url, params=self.params or None)
        if r.status_code in (401, 403):
            raise RuntimeError(f"feed rejected the request (HTTP {r.status_code}): check OTD_API_KEY")
        r.raise_for_status()
        body = r.content
        if body[:2] == b"\x1f\x8b":  # gzip body without a Content-Encoding header
            import gzip

            body = gzip.decompress(body)
        try:
            vehicles = parse_vehicle_positions(body)
        except Exception as e:
            # Say what came back (status page / JSON error / wrong URL) instead of a bare decode error.
            head = body[:160].decode("utf-8", "replace").replace("\n", " ").strip()
            raise RuntimeError(
                f"feed body is not GTFS-realtime ({type(e).__name__}); content-type={r.headers.get('content-type')!r} "
                f"bytes={len(body)} starts={head!r}"
            ) from None
        if self.ts_offset_s:
            for v in vehicles:
                v.ts += self.ts_offset_s
        return vehicles

    async def aclose(self) -> None:
        await self._http.aclose()


async def poll_loop(client: FeedClient, bus: LocalBus, interval_s: float, state: dict) -> None:
    """Poll forever with exponential backoff + jitter on failure."""
    backoff = interval_s
    while True:
        started = time.monotonic()
        try:
            vehicles = await client.fetch()
            await bus.publish(vehicles)
            state["last_ok"] = time.time()
            state["last_count"] = len(vehicles)
            backoff = interval_s
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            M.FEED_ERRORS.inc()
            state["last_error"] = f"{type(exc).__name__}: {exc}"
            backoff = min(120.0, max(backoff, interval_s) * 2)
            log.warning("feed error (%s); retry in ~%.0fs", state["last_error"], backoff)
        sleep = backoff if backoff > interval_s else max(0.5, interval_s - (time.monotonic() - started))
        await asyncio.sleep(sleep * random.uniform(0.9, 1.1))
