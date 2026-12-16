import pytest
from conftest import BBOX

from bustracker.eta import SpeedModel
from bustracker.pipeline import Pipeline
from bustracker.planner import plan
from bustracker.simulator import FleetSim
from bustracker.state import VehicleStore

T0 = 1_765_254_600  # Tue 10:00 IST


@pytest.fixture
def live(static, net):
    p = Pipeline(VehicleStore(7), static, SpeedModel(), BBOX)
    sim = FleetSim(net, 48, seed=11, ts0=T0)
    ts = T0
    for _ in range(90):
        ts += 10
        p.process(sim.step(ts))
    return p, ts


def trip_ends(static, p):
    """Origin and destination sitting right on two stops of one pattern."""
    pat = static.pattern(next(iter(p.by_pattern)))
    a, b = pat.stops[3], pat.stops[10]
    return pat, (a.lat + 0.0003, a.lon), (b.lat, b.lon + 0.0003)


def test_now_plan_finds_live_bus_in_right_direction(static, live):
    p, ts = live
    pat, o, d = trip_ends(static, p)
    res = plan(p, o, d, None, now=ts)
    assert res["mode"] == "now" and res["options"]
    opt = next(x for x in res["options"] if x["route_id"] == pat.route_id)
    assert opt["board"]["walk_m"] < 150 and opt["alight"]["walk_m"] < 150
    assert opt["ride_s"] > 0 and opt["stops"] >= 5
    assert opt["total_s"] == pytest.approx(
        opt["board"]["walk_s"] + opt["wait_s"] + opt["ride_s"] + opt["alight"]["walk_s"], abs=3
    )
    assert opt["arrive_ts"] == pytest.approx(ts + opt["total_s"], abs=2)
    assert opt["shape"] and len(opt["shape"]) >= 2
    if opt["live"]:
        assert opt["vehicle_id"] in p.tracks and not opt["estimate"]


def test_never_suggests_riding_backwards(static, live):
    p, ts = live
    pat, o, d = trip_ends(static, p)
    for x in plan(p, d, o, None, now=ts)["options"]:  # reversed trip
        pp = static.pattern(x["pattern_id"])
        board = next(s for s in pp.stops if s.stop_id == x["board"]["stop_id"])
        alight = next(s for s in pp.stops if s.stop_id == x["alight"]["stop_id"])
        assert alight.dist > board.dist


def test_future_departure_is_flagged_as_estimate_and_uses_that_hour(static, live):
    p, ts = live
    _, o, d = trip_ends(static, p)
    later = ts + 3 * 3600
    res = plan(p, o, d, later, now=ts)
    assert res["mode"] == "later" and res["depart_ts"] == later
    assert res["options"] and all(x["estimate"] and not x["live"] for x in res["options"])
    assert all(x["board_ts"] >= later for x in res["options"])


def test_departure_within_two_minutes_counts_as_now(static, live):
    p, ts = live
    _, o, d = trip_ends(static, p)
    assert plan(p, o, d, ts + 60, now=ts)["mode"] == "now"


def test_route_filter(static, live):
    p, ts = live
    pat, o, d = trip_ends(static, p)
    short = static.route(pat.route_id)["short_name"]
    res = plan(p, o, d, None, now=ts, route=short)
    assert res["options"] and {x["route_id"] for x in res["options"]} == {pat.route_id}
    assert plan(p, o, d, None, now=ts, route="999")["notes"]


def test_walk_only_and_no_stops_cases(static, live):
    p, ts = live
    res = plan(p, (28.6, 77.2), (28.6005, 77.2005), None, now=ts)
    assert res["walk_only"]["duration_s"] < 200
    far = plan(p, (28.95, 77.75), (28.94, 77.74), None, now=ts)  # inside bbox, no stops nearby
    assert not far["options"] and far["notes"]


def test_track_reports_destination_progress_and_arrival(static, live):
    p, ts = live
    vid, tr = next(iter(p.tracks.items()))
    pat = static.pattern(tr.pattern_id)
    dest = next(s for s in pat.stops if s.dist > tr.dist + 1500)
    t = p.track(vid, dest.stop_id, now=ts)
    assert t["tracked"] and t["status"] == "running" and t["next_stop"]["eta_s"] >= 0
    d = t["dest"]
    assert d["status"] == "ahead" and d["stops_away"] >= 2 and d["eta_low_s"] <= d["eta_s"] <= d["eta_high_s"]
    assert d["distance_m"] == pytest.approx(dest.dist - tr.dist, abs=1)
    # bus sitting at the stop -> arrived; well beyond -> passed
    tr.dist = dest.dist - 5
    assert p.track(vid, dest.stop_id, now=ts)["dest"]["status"] == "arrived"
    tr.dist = dest.dist + 400
    assert p.track(vid, dest.stop_id, now=ts)["dest"]["status"] == "passed"


def test_track_unknown_and_wrong_route_stop(static, live):
    p, ts = live
    assert p.track("NOPE") is None
    vid, tr = next(iter(p.tracks.items()))
    pat = static.pattern(tr.pattern_id)
    other = next(
        s["stop_id"]
        for s in static.stops_in_bbox(76.0, 28.0, 78.0, 29.0, 600)
        if s["stop_id"] not in {x.stop_id for x in pat.stops}
    )
    assert p.track(vid, other, now=ts)["dest"]["status"] == "not_on_route"


def test_route_detail_lists_both_directions_with_live_buses(static, live):
    p, ts = live
    d = p.route_detail("R101", now=ts)
    assert d["route"]["short_name"] == "101" and len(d["directions"]) == 2
    assert all(x["shape"] and x["stops"] for x in d["directions"])
    assert p.route_detail("R999") is None


def _find_transfer_trip(static, p, ts):
    stops = static.all_stops()
    for a in stops[::7]:
        for b in stops[3::7]:
            res = plan(p, (a[2], a[3]), (b[2], b[3]), None, now=ts)
            if res["options"] and res["options"][0]["transfers"] == 1:
                return res
    return None


def test_one_change_journey_offered_when_no_direct_bus(static, live):
    p, ts = live
    res = _find_transfer_trip(static, p, ts)
    assert res is not None, "sim network should contain pairs reachable only with a change"
    assert any("one change" in n for n in res["notes"])
    o = res["options"][0]
    l1, l2 = o["legs"]
    assert l1["route_id"] != l2["route_id"]
    assert l1["alight"]["name"] == o["transfer"]["name"] and l2["board"]["name"] == o["transfer"]["to_name"]
    walk = l1["board"]["walk_s"] + l2["board"]["walk_s"] + l2["alight"]["walk_s"]
    assert o["total_s"] == pytest.approx(walk + l1["wait_s"] + l1["ride_s"] + l2["wait_s"] + l2["ride_s"], abs=4)
    assert l2["board_ts"] >= l1["board_ts"] + l1["ride_s"] - 2  # cannot board bus 2 before bus 1 arrives
    assert o["arrive_ts"] == pytest.approx(ts + o["total_s"], abs=2)
    assert o["board"] == l1["board"] and o["alight"] == l2["alight"]
    assert l1["shape"] and l2["shape"] and "shape" not in o  # each bus carries its own line; no duplicate


def test_direct_options_are_marked_and_suppress_transfers(static, live):
    p, ts = live
    _, o, d = trip_ends(static, p)
    res = plan(p, o, d, None, now=ts)
    assert res["options"] and all(x["transfers"] == 0 for x in res["options"])
