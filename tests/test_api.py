import json
import time

import pytest
from fastapi.testclient import TestClient

from bustracker.app import create_app
from bustracker.config import Settings


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    s = Settings(
        mode="sim",
        data_dir=tmp_path_factory.mktemp("data"),
        sim_routes=6,
        sim_vehicles=60,
        sim_warmup_hours=3,
        poll_interval_s=0.2,
        h3_res=7,
    )
    with TestClient(create_app(s)) as c:
        for _ in range(100):
            if c.get("/readyz").status_code == 200:
                break
            time.sleep(0.1)
        yield c


def test_health_ready_metrics(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json()["status"] == "ready"
    m = client.get("/metrics").text
    assert "bt_vehicles_tracked" in m and "bt_fanout_seconds" in m


def test_index_and_vendored_assets_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Delhi Live Bus Tracker" in r.text
    assert "unpkg" not in r.text and "cdn" not in r.text.lower()
    assert client.get("/static/vendor/maplibre-gl.js").status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"


def test_vehicles_bbox_and_route_filter(client):
    allv = client.get("/api/vehicles").json()
    assert allv["count"] > 40
    box = client.get("/api/vehicles?bbox=77.0,28.4,77.5,28.9").json()
    assert box["count"] == allv["count"]
    tiny = client.get("/api/vehicles?bbox=70,10,70.1,10.1").json()
    assert tiny["count"] == 0
    rid = allv["vehicles"][0][5]
    assert all(v[5] == rid for v in client.get(f"/api/vehicles?route={rid}").json()["vehicles"])


def test_bad_input_is_rejected_cleanly(client):
    assert client.get("/api/vehicles?bbox=oops").status_code == 400
    assert client.get("/api/stops?bbox=1,2,3").status_code == 400
    assert client.get("/api/vehicles/NOPE").status_code == 404
    assert client.get("/api/stops/NOPE/arrivals").status_code == 404


def test_vehicle_detail_and_stop_arrivals(client):
    vid = client.get("/api/vehicles").json()["vehicles"][0][0]
    d = client.get(f"/api/vehicles/{vid}").json()
    assert d["tracked"] and d["upcoming"]
    stop_id = d["upcoming"][0]["stop_id"]
    a = client.get(f"/api/stops/{stop_id}/arrivals").json()
    assert a["stop"]["stop_id"] == stop_id
    assert any(x["vehicle_id"] == vid for x in a["arrivals"])
    assert all(a["arrivals"][i]["eta_s"] <= a["arrivals"][i + 1]["eta_s"] for i in range(len(a["arrivals"]) - 1))


def test_stats(client):
    s = client.get("/api/stats").json()
    assert s["mode"] == "sim" and s["vehicles"] > 40 and s["eta_model"]["observations"] > 0


def test_websocket_end_to_end(client):
    with client.websocket_connect("/ws") as ws:
        assert json.loads(ws.receive_text())["t"] == "hello"
        ws.send_text(json.dumps({"op": "sub", "bbox": [76.6, 28.0, 77.9, 29.2]}))
        snap = json.loads(ws.receive_text())
        assert snap["t"] == "s" and len(snap["v"]) > 40
        ws.send_text("{not json")  # must not kill the connection
        ws.send_text(json.dumps({"op": "sub", "bbox": ["a"]}))
        ws.send_text(json.dumps({"op": "ping"}))
        seen = set()
        for _ in range(30):
            seen.add(json.loads(ws.receive_text())["t"])
            if {"d", "pong"} <= seen:
                break
        assert {"d", "pong"} <= seen


def _two_stops_on_one_bus(client):
    vid = client.get("/api/vehicles").json()["vehicles"][0][0]
    up = client.get(f"/api/vehicles/{vid}").json()["upcoming"]
    return vid, up[2], up[min(9, len(up) - 1)]


def test_plan_endpoint_now_and_later(client):
    _, a, b = _two_stops_on_one_bus(client)
    q = f"from={a['lat']},{a['lon']}&to={b['lat']},{b['lon']}"
    now = client.get(f"/api/plan?{q}").json()
    assert now["mode"] == "now" and now["options"]
    later = client.get(f"/api/plan?{q}&depart={int(time.time()) + 7200}").json()
    assert later["mode"] == "later" and later["options"]
    assert client.get(f"/api/plan?{q}&route=999").json()["notes"]


def test_plan_endpoint_validates_input(client):
    ok = "from=28.6,77.2&to=28.61,77.21"
    assert client.get("/api/plan?from=x&to=1,2").status_code == 400
    assert client.get("/api/plan?from=10,10&to=28.6,77.2").status_code == 400  # outside Delhi NCR
    assert client.get(f"/api/plan?{ok}&depart=abc").status_code == 400
    assert client.get(f"/api/plan?{ok}&depart={int(time.time()) + 10 * 86400}").status_code == 400
    assert client.get(f"/api/plan?{ok}&depart={int(time.time()) - 86400}").status_code == 400
    assert client.get("/api/plan?to=28.6,77.2").status_code == 422


def test_stop_search_route_lookup_and_track(client):
    assert client.get("/api/stops/search?q=a").status_code == 422  # too short
    hits = client.get("/api/stops/search?q=%231").json()["stops"]
    assert hits and all("#1" in h["name"] for h in hits)
    assert client.get("/api/stops/search?q=100%25_'--").status_code == 200  # odd input is just text
    assert client.get("/api/routes/101").json()["route"]["short_name"] == "101"
    assert client.get("/api/routes/R101").status_code == 200
    assert client.get("/api/routes/zzz").status_code == 404
    vid, _, b = _two_stops_on_one_bus(client)
    t = client.get(f"/api/track/{vid}?dest={b['stop_id']}").json()
    assert t["tracked"] and t["dest"]["stop_id"] == b["stop_id"]
    assert client.get("/api/track/NOPE").status_code == 404


def test_all_stops_compact(client):
    r = client.get("/api/stops/all")
    assert r.status_code == 200
    stops = r.json()["stops"]
    assert len(stops) > 10
    sid, name, lat, lon = stops[0]
    assert isinstance(sid, str) and isinstance(name, str) and 28 < lat < 29.3 and 76 < lon < 78
    # same ids the arrivals endpoint knows
    assert client.get(f"/api/stops/{sid}/arrivals").status_code == 200
    assert "max-age" in r.headers["cache-control"]


def test_app_is_installable_pwa(client):
    from pathlib import Path

    from bustracker.app import STATIC_DIR

    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]
    assert sw.headers["service-worker-allowed"] == "/" and "no-cache" in sw.headers["cache-control"]
    assert "__BUILD__" not in sw.text and "__SHELL__" not in sw.text
    shell = json.loads(sw.text.split("const SHELL = ")[1].split(";\n")[0])
    assert "/" in shell and "/static/pwa.js" in shell and "/static/manifest.webmanifest" in shell
    for path in shell:  # everything pre-cached must exist, or the worker would fail to install
        assert client.get(path).status_code == 200, path

    m = client.get("/static/manifest.webmanifest")
    assert "manifest" in m.headers["content-type"]
    man = m.json()
    assert man["display"] == "standalone" and man["start_url"] == "/" and man["shortcuts"]
    purposes = {i["purpose"] for i in man["icons"]}
    assert {"any", "maskable"} <= purposes
    for icon in man["icons"]:
        assert (Path(STATIC_DIR) / icon["src"].removeprefix("/static/")).is_file()


def test_asset_links_for_the_android_app(client, tmp_path):
    assert client.get("/.well-known/assetlinks.json").status_code == 404  # not configured -> not published
    s = Settings(mode="sim", data_dir=tmp_path, sim_routes=3, sim_vehicles=10, sim_warmup_hours=1,
                 android_package="com.example.delhibuses", android_sha256=("AA:BB:CC",))
    with TestClient(create_app(s)) as c:
        r = c.get("/.well-known/assetlinks.json")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    t = r.json()[0]["target"]
    assert t["namespace"] == "android_app" and t["package_name"] == "com.example.delhibuses"
    assert t["sha256_cert_fingerprints"] == ["AA:BB:CC"]
