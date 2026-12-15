import asyncio

import httpx
import pytest
from google.transit import gtfs_realtime_pb2

from bustracker.bus import LocalBus, RedisBus
from bustracker.feed import FeedClient, poll_loop
from bustracker.models import Vehicle


def feed_bytes(n=3) -> bytes:
    f = gtfs_realtime_pb2.FeedMessage()
    f.header.gtfs_realtime_version = "2.0"
    f.header.timestamp = 1_700_000_000
    for i in range(n):
        e = f.entity.add()
        e.id = str(i)
        e.vehicle.vehicle.id = f"V{i}"
        e.vehicle.trip.trip_id = f"T{i}"
        e.vehicle.position.latitude = 28.6 + i / 100
        e.vehicle.position.longitude = 77.2
    return f.SerializeToString()


async def test_fetch_sends_api_key_and_parses():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["key"] = req.headers.get("x-api-key")
        seen["ua"] = req.headers["user-agent"]
        return httpx.Response(200, content=feed_bytes())

    c = FeedClient("https://example.test/vp.pb", "SECRET", transport=httpx.MockTransport(handler))
    vs = await c.fetch()
    await c.aclose()
    assert seen["key"] == "SECRET" and seen["ua"].startswith("bustracker")
    assert [v.id for v in vs] == ["V0", "V1", "V2"]


async def test_poll_loop_survives_outage_and_recovers():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503)  # portal outage
        if calls["n"] == 2:
            return httpx.Response(200, content=b"<html>not protobuf</html>")  # garbage
        return httpx.Response(200, content=feed_bytes())

    bus, got, state = LocalBus(), [], {}
    bus.subscribe(lambda vs: got.append(vs))
    client = FeedClient("https://example.test/vp.pb", None, transport=httpx.MockTransport(handler))
    task = asyncio.create_task(poll_loop(client, bus, 0.01, state))
    for _ in range(200):
        await asyncio.sleep(0.05)
        if got:
            break
    task.cancel()
    await client.aclose()
    assert got and len(got[0]) == 3, "loop must recover after HTTP 5xx and garbage payloads"
    assert calls["n"] >= 3 and "last_ok" in state


async def test_redis_bus_roundtrip_preserves_vehicles():
    fakeredis = pytest.importorskip("fakeredis")
    r = fakeredis.FakeAsyncRedis()
    bus = RedisBus("redis://unused", client=r)
    got: list[list[Vehicle]] = []
    bus.subscribe(lambda vs: got.append(vs))
    await bus.start()
    await asyncio.sleep(0.1)
    sent = [Vehicle("a", 28.61, 77.21, 123, "T1", "R1", 90.0, 4.5), Vehicle("b", 28.5, 77.1, 124)]
    await bus.publish(sent)
    for _ in range(50):
        await asyncio.sleep(0.05)
        if got:
            break
    await bus.stop()
    assert got and got[0][0].trip_id == "T1" and got[0][0].speed == 4.5
    assert [(v.id, v.lat, v.lon, v.ts) for v in got[0]] == [(v.id, v.lat, v.lon, v.ts) for v in sent]


@pytest.mark.asyncio
async def test_gzip_body_is_decoded():
    import gzip

    c = FeedClient(
        "https://example.test/vp.pb",
        "K",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=gzip.compress(feed_bytes()))),
    )
    assert len(await c.fetch()) == 3
    await c.aclose()


@pytest.mark.asyncio
async def test_non_protobuf_body_is_described():
    c = FeedClient(
        "https://example.test/vp.pb",
        "K",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"message": "nope"})),
    )
    with pytest.raises(RuntimeError, match="not GTFS-realtime.*content-type.*message"):
        await c.fetch()
    await c.aclose()


@pytest.mark.asyncio
async def test_url_query_string_is_preserved():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        return httpx.Response(200, content=feed_bytes())

    url = "https://example.test/get-file?agency=delhi-buses&category=realtime_gtfs&filename=VehiclePositions.pb"
    c = FeedClient(url, "K", transport=httpx.MockTransport(handler))
    await c.fetch()
    await c.aclose()
    assert seen["url"] == url
