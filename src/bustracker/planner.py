"""Door-to-door trip planning over *direct* bus routes.

For an origin, a destination and a departure time, finds routes that call near both,
in the right order, and estimates:

    walk to the boarding stop  ->  wait  ->  ride  ->  walk to the destination

* "Leave now": the wait comes from real buses currently approaching the boarding stop
  (the first one the rider can actually reach, given their walk), with the live ETA model.
* "Leave at HH:MM": there are no live buses for the future, so the ride is predicted with
  the historical pace for that hour and the wait is estimated as half the headway, where
  headway = full-trip time / buses currently serving the pattern. Such options are flagged
  as estimates.

Limitations (by design, for v1): direct routes only (no transfers); walking uses a
straight-line distance with a street-detour factor, not a pedestrian router.
"""

from __future__ import annotations

from dataclasses import dataclass

from .geo import haversine_m
from .pipeline import Pipeline

WALK_SPEED_MPS = 1.25  # ~4.5 km/h
DETOUR_FACTOR = 1.3  # straight line -> street distance
WALK_RADIUS_M = 900.0
MAX_STOPS_EACH_END = 15
MAX_OPTIONS = 6
DEFAULT_HEADWAY_S = 20 * 60
NOW_WINDOW_S = 120  # a departure this close counts as "now"
MAX_HORIZON_S = 48 * 3600


@dataclass(slots=True)
class Spot:
    stop_id: str
    seq: int
    dist: float
    walk_m: float


def _walk_s(straight_m: float) -> float:
    return straight_m * DETOUR_FACTOR / WALK_SPEED_MPS


def _stop_json(stop: dict, walk_m: float) -> dict:
    return {
        "stop_id": stop["stop_id"],
        "name": stop["name"],
        "lat": stop["lat"],
        "lon": stop["lon"],
        "walk_m": round(walk_m * DETOUR_FACTOR),
        "walk_s": round(_walk_s(walk_m)),
    }


def headway_s(pipe: Pipeline, pattern_id: int, now: float) -> tuple[float, bool]:
    """(estimated headway, has_live_buses) for a pattern."""
    pattern = pipe.static.pattern(pattern_id) if pipe.static else None
    n = len(pipe.by_pattern.get(pattern_id, ()))
    if pattern is None or n == 0:
        return DEFAULT_HEADWAY_S, False
    cycle = pipe.model.predict(pattern.shape_key, 0.0, pattern.line.length, now).eta_s
    return max(120.0, cycle / n), True


def plan(
    pipe: Pipeline,
    origin: tuple[float, float],
    dest: tuple[float, float],
    depart_ts: float | None = None,
    now: float | None = None,
    route: str | None = None,
) -> dict:
    import time

    static = pipe.static
    now = time.time() if now is None else now
    depart = now if depart_ts is None or depart_ts - now < NOW_WINDOW_S else depart_ts
    live_mode = depart - now < NOW_WINDOW_S
    out: dict = {
        "generated_at": int(now),
        "depart_ts": int(depart),
        "mode": "now" if live_mode else "later",
        "options": [],
        "walk_only": None,
        "notes": [],
    }
    direct_m = haversine_m(*origin, *dest)
    if direct_m < 1500:
        out["walk_only"] = {"distance_m": round(direct_m * DETOUR_FACTOR), "duration_s": round(_walk_s(direct_m))}
    if static is None:
        out["notes"].append("Static GTFS data is not loaded, so bus options are unavailable.")
        return out

    route_id = None
    if route:
        r = static.find_route(route)
        if r is None:
            out["notes"].append(f"No bus numbered {route!r}.")
            return out
        route_id = r["route_id"]

    near_o = static.stops_near(*origin, WALK_RADIUS_M, MAX_STOPS_EACH_END)
    near_d = static.stops_near(*dest, WALK_RADIUS_M, MAX_STOPS_EACH_END)
    if not near_o:
        out["notes"].append("No bus stops within a 900 m walk of your starting point.")
    if not near_d:
        out["notes"].append("No bus stops within a 900 m walk of your destination.")
    stops_by_id = {s["stop_id"]: s for s, _ in near_o + near_d}

    def spots(near: list[tuple[dict, float]]) -> dict[int, list[Spot]]:
        by_pattern: dict[int, list[Spot]] = {}
        for stop, walk in near:
            for pid, seq, dist in static.patterns_serving_stop(stop["stop_id"]):
                by_pattern.setdefault(pid, []).append(Spot(stop["stop_id"], seq, dist, walk))
        return by_pattern

    o_spots, d_spots = spots(near_o), spots(near_d)
    options = []
    for pid in o_spots.keys() & d_spots.keys():
        pattern = static.pattern(pid)
        if pattern is None or (route_id and pattern.route_id != route_id):
            continue
        # best (boarding, alighting) pair for this pattern: boarding must come first
        best = None
        for o in o_spots[pid]:
            for d in d_spots[pid]:
                if d.dist <= o.dist + 100:
                    continue
                score = _walk_s(o.walk_m) + _walk_s(d.walk_m) + (d.dist - o.dist) / 6.0
                if best is None or score < best[0]:
                    best = (score, o, d)
        if best is None:
            continue
        _, o, d = best
        walk_o_s, walk_d_s = _walk_s(o.walk_m), _walk_s(d.walk_m)
        ready_ts = depart + walk_o_s  # when the rider is standing at the stop

        vehicle_id, next_buses = None, []
        if live_mode:
            for vid in pipe.by_pattern.get(pid, ()):
                tr = pipe.tracks[vid]
                if tr.dist > o.dist - 20:
                    continue  # already passed the boarding stop
                eta = pipe._predict_stop(tr, pattern, o.dist, now).eta_s
                next_buses.append((eta, vid))
            next_buses.sort()
            catchable = [(e, v) for e, v in next_buses if now + e >= ready_ts - 20]
            if catchable:
                eta, vehicle_id = catchable[0]
                wait_s = max(0.0, now + eta - ready_ts)
                estimate = False
            else:
                hw, _ = headway_s(pipe, pid, now)
                wait_s, estimate = hw / 2, True
        else:
            hw, _ = headway_s(pipe, pid, depart)
            wait_s, estimate = hw / 2, True

        board_ts = ready_ts + wait_s
        ride = pipe.model.predict(pattern.shape_key, o.dist, d.dist, board_ts)
        total_s = walk_o_s + wait_s + ride.eta_s + walk_d_s
        route_row = static.route(pattern.route_id) or {}
        n_stops = sum(1 for s in pattern.stops if o.dist < s.dist <= d.dist)
        options.append(
            {
                "key": f"{pid}:{o.stop_id}:{d.stop_id}",
                "route_id": pattern.route_id,
                "route_name": route_row.get("short_name") or pattern.route_id,
                "headsign": pattern.headsign,
                "pattern_id": pid,
                "live": vehicle_id is not None,
                "estimate": estimate,
                "vehicle_id": vehicle_id,
                "next_buses": [{"vehicle_id": v, "eta_s": round(e)} for e, v in next_buses[:3]],
                "board": _stop_json(stops_by_id[o.stop_id], o.walk_m),
                "alight": _stop_json(stops_by_id[d.stop_id], d.walk_m),
                "wait_s": round(wait_s),
                "ride_s": round(ride.eta_s),
                "ride_low_s": round(ride.low),
                "ride_high_s": round(ride.high),
                "stops": n_stops,
                "total_s": round(total_s),
                "board_ts": int(board_ts),
                "arrive_ts": int(depart + total_s),
                "shape": [[round(lo, 5), round(la, 5)] for la, lo in pattern.line.slice(o.dist, d.dist)],
            }
        )
    # best arrival first; among equals prefer options with a real bus on the way
    options.sort(key=lambda x: (x["arrive_ts"], not x["live"]))
    seen: set[str] = set()
    for opt in options:  # one option per route number (its best direction/stop pair)
        if opt["route_id"] in seen:
            continue
        seen.add(opt["route_id"])
        out["options"].append(opt)
        if len(out["options"]) >= MAX_OPTIONS:
            break
    if not out["options"] and not out["notes"]:
        out["notes"].append("No direct bus found between these places. Try a spot closer to a main road.")
    if out["walk_only"] and out["options"]:
        out["walk_only"]["faster_than_bus"] = out["walk_only"]["duration_s"] <= out["options"][0]["total_s"]
    return out
