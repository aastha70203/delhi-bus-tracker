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

When no direct bus exists, journeys with ONE change (bus A, walk or stay at the transfer
stop, bus B) are searched; the second bus's wait is timed from when the first one arrives.

Limitations (by design): at most one transfer; walking uses a straight-line distance with a
street-detour factor, not a pedestrian router.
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
MAX_TRANSFER_OPTIONS = 4
MAX_PATTERNS_PER_END = 80  # cap on candidate buses per end when searching transfers
TRANSFER_WALK_M = 250.0  # max straight-line walk between the two buses' stops
TRANSFER_CELL = 0.003  # grid cell (deg, ~330 m) used to find nearby stops
DEFAULT_HEADWAY_S = 20 * 60
NOW_WINDOW_S = 120  # a departure this close counts as "now"
MAX_HORIZON_S = 48 * 3600


@dataclass(slots=True)
class Spot:
    stop_id: str
    seq: int
    dist: float
    walk_m: float


def fare_inr(ride_m: float) -> tuple[int, int]:
    """Indicative (non-AC, AC) fare in rupees for a ride of `ride_m` metres, from the published DTC
    distance slabs (non-AC 5/10/15 at 4/10 km; AC 10/15/20/25 at 4/8/12 km). The feed carries no
    fares and does not say which buses are AC, so both are shown and flagged as approximate."""
    km = ride_m / 1000.0
    non_ac = 5 if km <= 4 else 10 if km <= 10 else 15
    ac = 10 if km <= 4 else 15 if km <= 8 else 20 if km <= 12 else 25
    return non_ac, ac


def _fare_json(*ride_m: float) -> dict:
    fares = [fare_inr(m) for m in ride_m]
    return {"non_ac": sum(f[0] for f in fares), "ac": sum(f[1] for f in fares), "approx": True}


def _shape(pattern, start: float, end: float, min_gap_deg: float = 1.5e-4) -> list[list[float]]:
    """The ride's polyline for the map, thinned so points are >= ~15 m apart (long routes carry thousands of
    points the screen cannot show; this keeps responses small on slow mobile connections)."""
    out: list[list[float]] = []
    last = None
    pts = pattern.line.slice(start, end)
    for i, (la, lo) in enumerate(pts):
        if last is None or i == len(pts) - 1 or (la - last[0]) ** 2 + (lo - last[1]) ** 2 >= min_gap_deg**2:
            out.append([round(lo, 5), round(la, 5)])
            last = (la, lo)
    return out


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


def _leg_timing(pipe: Pipeline, pid: int, pattern, o_dist: float, d_dist: float,
                ready_ts: float, depart: float, now: float, live_mode: bool) -> dict:
    """Wait + ride for one bus leg boarding at `o_dist` once the rider is at the stop at `ready_ts`."""
    vehicle_id, next_buses = None, []
    if live_mode:
        for vid in pipe.by_pattern.get(pid, ()):
            tr = pipe.tracks[vid]
            if tr.dist > o_dist - 20:
                continue  # already passed the boarding stop
            eta = pipe._predict_stop(tr, pattern, o_dist, now).eta_s
            next_buses.append((eta, vid))
        next_buses.sort()
        catchable = [(e, v) for e, v in next_buses if now + e >= ready_ts - 20]
        if catchable:
            eta, vehicle_id = catchable[0]
            wait_s, estimate = max(0.0, now + eta - ready_ts), False
        else:
            wait_s, estimate = headway_s(pipe, pid, now)[0] / 2, True
    else:
        wait_s, estimate = headway_s(pipe, pid, depart)[0] / 2, True
    board_ts = ready_ts + wait_s
    ride = pipe.model.predict(pattern.shape_key, o_dist, d_dist, board_ts)
    return {"wait_s": wait_s, "estimate": estimate, "vehicle_id": vehicle_id, "next_buses": next_buses,
            "board_ts": board_ts, "ride": ride}


def _leg_json(static, pattern, pid: int, t: dict, board: dict, alight: dict, o_dist: float, d_dist: float) -> dict:
    route_row = static.route(pattern.route_id) or {}
    return {
        "route_id": pattern.route_id,
        "route_name": route_row.get("short_name") or pattern.route_id,
        "headsign": pattern.headsign,
        "pattern_id": pid,
        "live": t["vehicle_id"] is not None,
        "estimate": t["estimate"],
        "vehicle_id": t["vehicle_id"],
        "next_buses": [{"vehicle_id": v, "eta_s": round(e)} for e, v in t["next_buses"][:3]],
        "board": board,
        "alight": alight,
        "wait_s": round(t["wait_s"]),
        "ride_s": round(t["ride"].eta_s),
        "ride_low_s": round(t["ride"].low),
        "ride_high_s": round(t["ride"].high),
        "stops": sum(1 for s in pattern.stops if o_dist < s.dist <= d_dist),
        "ride_m": round(d_dist - o_dist),
        "fare": _fare_json(d_dist - o_dist),
        "board_ts": int(t["board_ts"]),
        "shape": _shape(pattern, o_dist, d_dist),
    }


def _transfer_candidates(static, o_spots: dict[int, list[Spot]], d_spots: dict[int, list[Spot]]) -> list[tuple]:
    """Cheap scan for (bus A, bus B) pairs that share (or nearly share) a stop.

    Returns [(score, pidA, o, xa_stop, pidB, xb_stop, d, walk_m)] best-first, one per route pair."""
    def top(spots: dict[int, list[Spot]]) -> list[int]:
        ranked = sorted(spots, key=lambda p: min(sp.walk_m for sp in spots[p]))
        return ranked[:MAX_PATTERNS_PER_END]

    # grid index of every stop on the candidate "second" buses
    grid: dict[tuple[int, int], list[tuple[int, object]]] = {}
    pats_b = {}
    for pid in top(d_spots):
        pat = static.pattern(pid)
        if pat is None:
            continue
        pats_b[pid] = pat
        last_d = max(sp.dist for sp in d_spots[pid])
        for st in pat.stops:
            if st.dist >= last_d:
                break
            grid.setdefault((round(st.lat / TRANSFER_CELL), round(st.lon / TRANSFER_CELL)), []).append((pid, st))

    best: dict[tuple[str, str], tuple] = {}
    for pa in top(o_spots):
        pat_a = static.pattern(pa)
        if pat_a is None:
            continue
        for o in o_spots[pa]:
            for xa in pat_a.stops:
                if xa.dist <= o.dist + 300:
                    continue
                cx, cy = round(xa.lat / TRANSFER_CELL), round(xa.lon / TRANSFER_CELL)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for pb, xb in grid.get((cx + dx, cy + dy), ()):
                            pat_b = pats_b[pb]
                            if pat_b.route_id == pat_a.route_id:
                                continue
                            tw = 0.0 if xa.stop_id == xb.stop_id else haversine_m(xa.lat, xa.lon, xb.lat, xb.lon)
                            if tw > TRANSFER_WALK_M:
                                continue
                            for d in d_spots[pb]:
                                if d.dist <= xb.dist + 300:
                                    continue
                                score = (_walk_s(o.walk_m) + (xa.dist - o.dist) / 6.0 + _walk_s(tw) + 420.0
                                         + (d.dist - xb.dist) / 6.0 + _walk_s(d.walk_m))
                                key = (pat_a.route_id, pat_b.route_id)
                                if key not in best or score < best[key][0]:
                                    best[key] = (score, pa, o, xa, pb, xb, d, tw)
    return sorted(best.values(), key=lambda c: c[0])


def _transfer_options(pipe: Pipeline, static, o_spots, d_spots, stops_by_id: dict,
                      depart: float, now: float, live_mode: bool) -> list[dict]:
    out = []
    for _, pa, o, xa, pb, xb, d, tw in _transfer_candidates(static, o_spots, d_spots)[:10]:
        pat_a, pat_b = static.pattern(pa), static.pattern(pb)
        walk_o_s, walk_d_s, walk_x_s = _walk_s(o.walk_m), _walk_s(d.walk_m), _walk_s(tw)
        t1 = _leg_timing(pipe, pa, pat_a, o.dist, xa.dist, depart + walk_o_s, depart, now, live_mode)
        arrive_x = t1["board_ts"] + t1["ride"].eta_s
        t2 = _leg_timing(pipe, pb, pat_b, xb.dist, d.dist, arrive_x + walk_x_s, depart, now, live_mode)
        total_s = (t2["board_ts"] + t2["ride"].eta_s + walk_d_s) - depart
        xa_json = {"stop_id": xa.stop_id, "name": xa.name, "lat": xa.lat, "lon": xa.lon, "walk_m": 0, "walk_s": 0}
        xb_json = {"stop_id": xb.stop_id, "name": xb.name, "lat": xb.lat, "lon": xb.lon,
                   "walk_m": round(tw * DETOUR_FACTOR), "walk_s": round(walk_x_s)}
        leg1 = _leg_json(static, pat_a, pa, t1, _stop_json(stops_by_id[o.stop_id], o.walk_m), xa_json, o.dist, xa.dist)
        leg2 = _leg_json(static, pat_b, pb, t2, xb_json, _stop_json(stops_by_id[d.stop_id], d.walk_m), xb.dist, d.dist)
        out.append(
            {
                "key": f"{pa}:{o.stop_id}:{xa.stop_id}>{pb}:{xb.stop_id}:{d.stop_id}",
                "transfers": 1,
                "legs": [leg1, leg2],
                "route_name": f"{leg1['route_name']} + {leg2['route_name']}",
                "route_id": f"{leg1['route_id']}+{leg2['route_id']}",
                "headsign": leg2["headsign"],
                "fare": _fare_json(leg1["ride_m"], leg2["ride_m"]),
                "live": leg1["live"],
                "estimate": leg1["estimate"] or leg2["estimate"],
                "vehicle_id": leg1["vehicle_id"],
                "next_buses": leg1["next_buses"],
                "board": leg1["board"],
                "alight": leg2["alight"],
                "transfer": {"name": xa.name, "walk_s": round(walk_x_s), "walk_m": round(tw * DETOUR_FACTOR),
                             "to_name": xb.name, "same_stop": xa.stop_id == xb.stop_id},
                "wait_s": leg1["wait_s"],
                "wait2_s": leg2["wait_s"],
                "ride_s": leg1["ride_s"] + leg2["ride_s"],
                "ride_low_s": leg1["ride_low_s"] + leg2["ride_low_s"],
                "ride_high_s": leg1["ride_high_s"] + leg2["ride_high_s"],
                "stops": leg1["stops"] + leg2["stops"],
                "total_s": round(total_s),
                "board_ts": leg1["board_ts"],
                "arrive_ts": int(depart + total_s),
            }
        )
    out.sort(key=lambda x: (x["arrive_ts"], not x["live"]))
    return out[:MAX_TRANSFER_OPTIONS]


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

    route_ids: set[str] | None = None
    if route:
        rs = static.routes_for_number(route)
        if not rs:
            out["notes"].append(f"No bus numbered {route!r}.")
            return out
        route_ids = {r["route_id"] for r in rs}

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
        if pattern is None or (route_ids and pattern.route_id not in route_ids):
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
        t = _leg_timing(pipe, pid, pattern, o.dist, d.dist, ready_ts, depart, now, live_mode)
        wait_s, estimate, vehicle_id = t["wait_s"], t["estimate"], t["vehicle_id"]
        next_buses, board_ts, ride = t["next_buses"], t["board_ts"], t["ride"]
        total_s = walk_o_s + wait_s + ride.eta_s + walk_d_s
        route_row = static.route(pattern.route_id) or {}
        n_stops = sum(1 for s in pattern.stops if o.dist < s.dist <= d.dist)
        options.append(
            {
                "key": f"{pid}:{o.stop_id}:{d.stop_id}",
                "transfers": 0,
                "route_id": pattern.route_id,
                "route_name": route_row.get("short_name") or pattern.route_id,
                "headsign": pattern.headsign,
                "pattern_id": pid,
                "live": vehicle_id is not None,
                "estimate": estimate,
                "vehicle_id": vehicle_id,
                "next_buses": [{"vehicle_id": v, "eta_s": round(e)} for e, v in next_buses[:3]],
                "fare": _fare_json(d.dist - o.dist),
                "ride_m": round(d.dist - o.dist),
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
                "shape": _shape(pattern, o.dist, d.dist),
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
    if not out["options"] and not route_ids and o_spots and d_spots:
        out["options"] = _transfer_options(pipe, static, o_spots, d_spots, stops_by_id, depart, now, live_mode)
        if out["options"]:
            out["notes"].append("No direct bus between these stops — showing options with one change.")
    if not out["options"] and not out["notes"]:
        out["notes"].append("No direct bus or one-change journey found between these places."
                            if not route_ids else "That bus doesn't run between these places.")
    if out["walk_only"] and out["options"]:
        out["walk_only"]["faster_than_bus"] = out["walk_only"]["duration_s"] <= out["options"][0]["total_s"]
    return out
