"""The live path end to end against a mocked OTD portal: HTTP feed + static GTFS, background load."""

import time

import httpx
import pytest
from fastapi.testclient import TestClient
from google.transit import gtfs_realtime_pb2

import bustracker.app as appmod
from bustracker.app import create_app
from bustracker.config import Settings
from bustracker.simulator import FleetSim, build_network, write_gtfs_zip


def feed_bytes(vehicles, strip_trip=False, ms=False) -> bytes:
    f = gtfs_realtime_pb2.FeedMessage()
    f.header.gtfs_realtime_version = "2.0"
    f.header.timestamp = int(time.time())
    for i, v in enumerate(vehicles):
        e = f.entity.add()
        e.id = str(i)
        e.vehicle.vehicle.id = v.id
        if not strip_trip:
            e.vehicle.trip.trip_id = v.trip_id
        e.vehicle.trip.route_id = v.route_id
        e.vehicle.position.latitude = v.lat
        e.vehicle.position.longitude = v.lon
        e.vehicle.position.bearing = v.bearing
        e.vehicle.position.speed = v.speed
        e.vehicle.timestamp = v.ts * 1000 if ms else v.ts
    return f.SerializeToString()


@pytest.fixture(scope="module")
def zip_path(tmp_path_factory):
    d = tmp_path_factory.mktemp("live")
    write_gtfs_zip(build_network(6, seed=3), d / "static.zip")
    return d / "static.zip"


def run_live(tmp_path, monkeypatch, zip_path, **feed_opts):
    net = build_network(6, seed=3)
    sim = FleetSim(net, 40, seed=9, ts0=time.time() - 600)
    seen = {"keys": []}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["keys"].append(req.headers.get("x-api-key"))
        if req.headers.get("x-fail"):
            return httpx.Response(503)
        return httpx.Response(200, content=feed_bytes(sim.step(time.time()), **feed_opts))

    real = appmod.FeedClient
    monkeypatch.setattr(
        appmod, "FeedClient", lambda url, key, **kw: real(url, key, transport=httpx.MockTransport(handler), **kw)
    )
    s = Settings(
        mode="live",
        otd_api_key="SECRET",
        gtfs_static_path=zip_path,
        data_dir=tmp_path,
        poll_interval_s=0.3,
        vehicle_positions_url="https://portal.test/api/realtime/VehiclePositions.pb",
    )
    return TestClient(create_app(s)), seen


def wait(client, cond, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        stats = client.get("/api/stats").json()
        if cond(stats):
            return stats
        time.sleep(0.2)
    raise AssertionError(client.get("/api/stats").json())


def test_live_mode_loads_static_in_background_and_matches_buses(tmp_path, monkeypatch, zip_path):
    client, seen = run_live(tmp_path, monkeypatch, zip_path)
    with client:
        assert client.get("/healthz").status_code == 200  # up immediately, before static data finishes
        st = wait(client, lambda s: s["static_status"] == "ready" and s["tracked_on_route"] > 20)
        assert st["mode"] == "live" and st["vehicles"] >= 35
        assert 34 <= st["feed"]["last_batch"]["received"] <= 40 and st["feed"]["trip_matched"] > 20
        assert abs(st["feed"]["last_batch"]["clock_skew_s"]) < 5
        assert set(seen["keys"]) == {"SECRET"}
        # once static data is in, ETAs and planning work on real feed data
        vid = client.get("/api/vehicles").json()["vehicles"][0][0]
        assert client.get(f"/api/vehicles/{vid}").json()["tracked"]
        assert client.get("/readyz").json()["status"] == "ready"


def test_live_mode_without_trip_ids_uses_route_matching(tmp_path, monkeypatch, zip_path):
    client, _ = run_live(tmp_path, monkeypatch, zip_path, strip_trip=True)
    with client:
        st = wait(client, lambda s: s["feed"]["route_matched"] > 15)
        assert st["feed"]["trip_matched"] == 0 and st["feed"]["last_batch"]["with_trip_id"] == 0


def test_millisecond_timestamps_are_normalised(tmp_path, monkeypatch, zip_path):
    client, _ = run_live(tmp_path, monkeypatch, zip_path, ms=True)
    with client:
        st = wait(client, lambda s: s["vehicles"] > 30)
        assert abs(st["feed"]["last_batch"]["clock_skew_s"]) < 5


def test_bad_static_url_is_reported_not_fatal(tmp_path, monkeypatch):
    s = Settings(
        mode="live", otd_api_key="k", gtfs_static_path=tmp_path / "missing.zip", data_dir=tmp_path, poll_interval_s=0.3
    )
    with TestClient(create_app(s)) as client:
        st = wait(client, lambda s: s["static_status"] == "error")
        assert "missing.zip" in st["static_error"] or "No such file" in st["static_error"]
        assert client.get("/healthz").status_code == 200 and client.get("/api/routes").json() == {"routes": []}
