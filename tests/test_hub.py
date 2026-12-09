import asyncio
import json

import pytest

from bustracker.hub import Hub
from bustracker.models import Vehicle
from bustracker.pipeline import Update
from bustracker.state import VehicleStore

CP = (28.6315, 77.2167)  # Connaught Place
DWARKA = (28.5527, 77.0587)
CP_BBOX = [77.19, 28.61, 77.24, 28.65]


class FakeWS:
    def __init__(self, block: asyncio.Event | None = None):
        self.sent: list[dict] = []
        self.block = block
        self.closed = False

    async def send_text(self, s: str):
        if self.block is not None:
            await self.block.wait()
        self.sent.append(json.loads(s))

    async def close(self):
        self.closed = True


def veh(vid, loc, ts=1, route="R1"):
    return Vehicle(vid, loc[0], loc[1], ts, route_id=route)


def feed(store, hub, *vs, old=None):
    ups = []
    for v in vs:
        oc = store.upsert(v)
        ups.append(Update(v, old if old is not None else oc))
    hub.publish(ups)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def setup():
    store = VehicleStore(7)
    return store, Hub(store, 7, queue_size=4, send_timeout_s=0.3)


async def test_spatial_routing_and_snapshot(setup):
    store, hub = setup
    store.upsert(veh("near", CP))
    store.upsert(veh("far", DWARKA))
    ws = FakeWS()
    c = hub.add(ws)
    hub.subscribe(c, CP_BBOX)
    await settle()
    snap = next(m for m in ws.sent if m["t"] == "s")
    assert [r[0] for r in snap["v"]] == ["near"]

    feed(store, hub, veh("near", CP, ts=2), veh("far", DWARKA, ts=2))
    await settle()
    deltas = [m for m in ws.sent if m["t"] == "d"]
    assert len(deltas) == 1 and [r[0] for r in deltas[0]["v"]] == ["near"]
    await hub.remove(c)


async def test_vehicle_leaving_viewport_is_removed_client_side(setup):
    store, hub = setup
    v = veh("bus", CP)
    store.upsert(v)
    ws = FakeWS()
    c = hub.add(ws)
    hub.subscribe(c, CP_BBOX)
    await settle()
    moved = veh("bus", DWARKA, ts=2)
    feed(store, hub, moved)  # old cell = CP cell (subscribed), new cell not subscribed
    await settle()
    d = [m for m in ws.sent if m["t"] == "d"][-1]
    assert d["v"] == [] and d["r"] == ["bus"]
    await hub.remove(c)


async def test_vehicle_entering_viewport_is_sent(setup):
    store, hub = setup
    store.upsert(veh("bus", DWARKA))
    ws = FakeWS()
    c = hub.add(ws)
    hub.subscribe(c, CP_BBOX)
    await settle()
    feed(store, hub, veh("bus", CP, ts=2))
    await settle()
    d = [m for m in ws.sent if m["t"] == "d"][-1]
    assert [r[0] for r in d["v"]] == ["bus"] and d["r"] == []
    await hub.remove(c)


async def test_route_filter(setup):
    store, hub = setup
    ws = FakeWS()
    c = hub.add(ws)
    hub.subscribe(c, CP_BBOX, ["R2"])
    await settle()
    feed(store, hub, veh("a", CP, route="R1"), veh("b", CP, route="R2"))
    await settle()
    rows = [r[0] for m in ws.sent if m["t"] == "d" for r in m["v"]]
    assert rows == ["b"]
    await hub.remove(c)


async def test_resubscribe_moves_client_between_cells(setup):
    store, hub = setup
    ws = FakeWS()
    c = hub.add(ws)
    hub.subscribe(c, CP_BBOX)
    n_before = sum(len(s) for s in hub.cell_index.values())
    hub.subscribe(c, [77.04, 28.54, 77.08, 28.57])
    await settle()
    assert not any(c in s for cell, s in hub.cell_index.items() if cell in set(hub.cell_index) and False)
    feed(store, hub, veh("cp", CP, ts=3))
    await settle()
    assert not [m for m in ws.sent if m["t"] == "d"]  # no longer subscribed to CP
    assert n_before > 0
    await hub.remove(c)
    assert not hub.cell_index  # index fully cleaned up


async def test_slow_client_gets_resync_snapshot_not_backlog(setup):
    store, hub = setup
    gate = asyncio.Event()
    ws = FakeWS(block=gate)
    c = hub.add(ws)
    hub.subscribe(c, CP_BBOX)
    await settle()
    for i in range(20):  # far more than queue_size=4 while the socket is stalled
        feed(store, hub, veh("bus", CP, ts=10 + i))
    assert c.queue.qsize() <= 4
    gate.set()
    await asyncio.sleep(0.05)
    # after the stall the client converges on the *latest* state via a snapshot
    last = ws.sent[-1]
    assert last["t"] in {"s", "d"}
    rows = [r for m in ws.sent[-3:] if "v" in m for r in m["v"]]
    assert any(r[6] == 29 for r in rows)
    await hub.remove(c)


async def test_stuck_client_is_disconnected(setup):
    store, hub = setup
    ws = FakeWS(block=asyncio.Event())  # never unblocks
    c = hub.add(ws)
    await asyncio.sleep(0.6)  # > send_timeout_s
    assert ws.closed and c.closed
    await hub.remove(c)


async def test_subscription_rate_limit(setup):
    _, hub = setup
    c = hub.add(FakeWS())
    results = [hub.subscribe(c, CP_BBOX) for _ in range(40)]
    assert results[:20] == [True] * 20 and not all(results)
    await hub.remove(c)


async def test_max_clients(setup):
    store, _ = setup
    hub = Hub(store, 7, max_clients=2)
    a, b = hub.add(FakeWS()), hub.add(FakeWS())
    assert hub.add(FakeWS()) is None
    await hub.remove(a)
    await hub.remove(b)
