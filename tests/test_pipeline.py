import pytest
from conftest import BBOX

from bustracker.eta import SpeedModel
from bustracker.models import Vehicle
from bustracker.pipeline import Pipeline
from bustracker.simulator import FleetSim
from bustracker.state import VehicleStore

T0 = 1_765_254_600


def make(static):
    return Pipeline(VehicleStore(7), static, SpeedModel(), BBOX)


def test_drops_out_of_bounds_and_stale(static):
    p = make(static)
    out = p.process([Vehicle("a", 0.0, 0.0, T0), Vehicle("b", 28.6, 77.2, T0)])
    assert [u.vehicle.id for u in out] == ["b"]
    assert p.process([Vehicle("b", 28.6001, 77.2, T0)]) == []  # same ts -> replay, dropped
    assert p.process([Vehicle("b", 28.6001, 77.2, T0 - 5)]) == []  # older -> dropped
    assert len(p.process([Vehicle("b", 28.6002, 77.2, T0 + 5)])) == 1


def test_reports_previous_cell_on_cell_change(static):
    p = make(static)
    p.process([Vehicle("b", 28.60, 77.20, T0)])
    u = p.process([Vehicle("b", 28.75, 77.40, T0 + 10)])[0]
    assert u.old_cell and u.old_cell != u.vehicle.cell


def test_bearing_is_derived_when_missing(static):
    p = make(static)
    p.process([Vehicle("b", 28.60, 77.20, T0)])
    u = p.process([Vehicle("b", 28.60, 77.21, T0 + 10)])[0]
    assert u.vehicle.bearing == pytest.approx(90, abs=2)


def test_fleet_is_tracked_arrivals_count_down_and_model_learns(static, net):
    p = make(static)
    sim = FleetSim(net, 40, seed=1, ts0=T0)
    ts = T0
    for _ in range(60):
        ts += 10
        p.process(sim.step(ts))
    assert len(p.tracks) >= 35 and p.model.observations > 500

    # pick a stop with an approaching bus and verify the ETA counts down as time passes
    vid, tr = next(iter(p.tracks.items()))
    pat = static.pattern(tr.pattern_id)
    stop = next(s for s in pat.stops if s.dist > tr.dist + 600)
    a1 = [a for a in p.arrivals_at_stop(stop.stop_id, now=ts) if a.vehicle_id == vid][0]
    a2 = [a for a in p.arrivals_at_stop(stop.stop_id, now=ts + 30) if a.vehicle_id == vid][0]
    assert a1.eta_s > 0 and a2.eta_s == pytest.approx(a1.eta_s - 30, abs=2)
    assert a1.eta_low_s <= a1.eta_s <= a1.eta_high_s
    assert a1.distance_m == pytest.approx(stop.dist - tr.dist, abs=1)

    d = p.vehicle_detail(vid, now=ts)
    assert d["tracked"] and d["upcoming"] and d["shape"]
    etas = [s["eta_s"] for s in d["upcoming"]]
    assert etas == sorted(etas)


def test_arrivals_exclude_buses_that_already_passed(static, net):
    p = make(static)
    sim = FleetSim(net, 24, seed=2, ts0=T0)
    ts = T0
    for _ in range(40):
        ts += 10
        p.process(sim.step(ts))
    for vid, tr in list(p.tracks.items())[:5]:
        pat = static.pattern(tr.pattern_id)
        passed = [s for s in pat.stops if s.dist < tr.dist - 50]
        for s in passed[-2:]:
            assert vid not in {
                a.vehicle_id for a in p.arrivals_at_stop(s.stop_id, now=ts, limit=500) if a.distance_m < 0
            }


def test_expiry_cleans_tracks_and_index(static, net):
    p = make(static)
    sim = FleetSim(net, 10, seed=3, ts0=T0)
    p.process(sim.step(T0 + 10))
    gone = p.expire(now=T0 + 10 + 1000, max_age_s=180)
    assert len(gone) >= 8 and not p.tracks and not p.by_pattern and not p.store.by_cell


def test_off_route_vehicle_is_not_tracked(static, net):
    p = make(static)
    sim = FleetSim(net, 4, seed=4, ts0=T0)
    vs = sim.step(T0 + 10)
    v = vs[0]
    v.lat, v.lon = v.lat + 0.1, v.lon + 0.1  # ~15 km off the shape, still inside the city bbox
    p.process([v])
    assert v.id not in p.tracks
    assert p.store.vehicles[v.id]  # but it's still shown on the map


def strip_trip_ids(vs):
    for v in vs:
        v.trip_id = None
    return vs


def test_route_matching_when_feed_has_no_trip_ids(static, net):
    """Some feeds give route_id but no trip_id: buses must still be matched, in the right direction."""
    with_trip = make(static)
    no_trip = make(static)
    sim_a, sim_b = FleetSim(net, 48, seed=21, ts0=T0), FleetSim(net, 48, seed=21, ts0=T0)
    ts = T0
    for _ in range(60):
        ts += 10
        with_trip.process(sim_a.step(ts))
        no_trip.process(strip_trip_ids(sim_b.step(ts)))
    assert len(no_trip.tracks) >= 0.85 * len(with_trip.tracks)
    agree = sum(
        1
        for vid, tr in no_trip.tracks.items()
        if vid in with_trip.tracks and with_trip.tracks[vid].pattern_id == tr.pattern_id
    )
    assert agree >= 0.9 * len(no_trip.tracks), (agree, len(no_trip.tracks))  # direction chosen correctly
    assert no_trip.match_modes["route"] > 0 and no_trip.model.observations > 200
    assert all(t.trip_id.startswith("route:") for t in no_trip.tracks.values())


def test_route_matched_bus_flips_direction_at_terminus(static, net):
    p = make(static)
    sim = FleetSim(net, 6, seed=5, ts0=T0)
    ts = T0
    seen: dict[str, set[int]] = {}
    for _ in range(900):  # long enough for several buses to reach a terminus and turn round
        ts += 20
        p.process(strip_trip_ids(sim.step(ts)))
        for vid, tr in p.tracks.items():
            seen.setdefault(vid, set()).add(tr.pattern_id)
    assert any(len(pids) >= 2 for pids in seen.values()), "no bus ever switched direction"


def test_batch_diagnostics_expose_feed_problems(static):
    p = make(static)
    p.process([Vehicle("a", 28.6, 77.2, T0, trip_id="R101-0-0"), Vehicle("b", 0.0, 0.0, T0)])
    lb = p.last_batch
    assert lb["received"] == 2 and lb["applied"] == 1 and lb["dropped"]["out_of_bounds"] == 1
    assert lb["with_trip_id"] == 1 and lb["clock_skew_s"] is not None
