"""Synthetic Delhi bus network + fleet, for demos, load tests and the ETA backtest.

The simulator emits the *same* artefacts a real agency does: a GTFS static zip and a stream
of vehicle positions. Everything downstream (loader, pipeline, hub, ETA model) runs
unmodified, which is what makes `MODE=sim` a faithful end-to-end rehearsal.

Routes are smooth curves between real Delhi landmarks – they do not follow actual roads.
Speeds follow a daily congestion profile (morning/evening peaks), per-segment factors and a
few persistent bottlenecks, plus dwell at stops and GPS noise, so there is real structure
for the ETA model to learn.
"""

from __future__ import annotations

import asyncio
import csv
import io
import math
import random
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .bus import LocalBus
from .eta import BIN_M, hour_bucket
from .geo import Polyline, haversine_m
from .models import Vehicle

LANDMARKS: dict[str, tuple[float, float]] = {
    "Connaught Place": (28.6315, 77.2167),
    "Kashmere Gate": (28.6677, 77.2283),
    "Anand Vihar": (28.6469, 77.3164),
    "Nehru Place": (28.5491, 77.2518),
    "Dwarka Sec 21": (28.5527, 77.0587),
    "Rohini": (28.7158, 77.1125),
    "Saket": (28.5245, 77.2066),
    "IGI Airport": (28.5562, 77.0999),
    "Lajpat Nagar": (28.5677, 77.2437),
    "Karol Bagh": (28.6519, 77.1909),
    "Mukherjee Nagar": (28.7056, 77.2147),
    "Mayur Vihar": (28.6081, 77.2943),
    "Janakpuri": (28.6219, 77.0878),
    "Okhla": (28.5355, 77.2750),
    "Azadpur": (28.7071, 77.1752),
    "Red Fort": (28.6562, 77.2410),
}

STOP_SPACING_M = 650.0
TRIPS_PER_PATTERN = 6


@dataclass
class SimRoute:
    route_id: str
    short_name: str
    long_name: str
    line: Polyline  # forward direction
    stop_ids: list[str]
    stop_dists: list[float]  # forward direction, metres
    seg_factor: list[float] = field(default_factory=list)

    def direction(self, d: int) -> tuple[Polyline, list[str], list[float]]:
        if d == 0:
            return self.line, self.stop_ids, self.stop_dists
        rev = Polyline(list(reversed(self.line.pts)))
        return rev, self.stop_ids[::-1], [self.line.length - x for x in reversed(self.stop_dists)]


@dataclass
class Network:
    routes: list[SimRoute]
    stops: dict[str, tuple[str, float, float]]  # id -> (name, lat, lon)
    _dir_cache: dict = field(default_factory=dict)

    def direction(self, ri: int, d: int):
        key = (ri, d)
        if key not in self._dir_cache:
            self._dir_cache[key] = self.routes[ri].direction(d)
        return self._dir_cache[key]


def _bezier(a, b, ctrl, step_m=100.0) -> list[tuple[float, float]]:
    approx = haversine_m(*a, *b) * 1.15
    n = max(8, int(approx / step_m))
    pts = []
    for i in range(n + 1):
        t = i / n
        la = (1 - t) ** 2 * a[0] + 2 * (1 - t) * t * ctrl[0] + t**2 * b[0]
        lo = (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * ctrl[1] + t**2 * b[1]
        pts.append((la, lo))
    return pts


def build_network(n_routes: int = 24, seed: int = 7) -> Network:
    rng = random.Random(seed)
    names = list(LANDMARKS)
    stops: dict[str, tuple[str, float, float]] = {}
    grid: dict[tuple[int, int], str] = {}
    routes: list[SimRoute] = []
    used: set[frozenset[str]] = set()

    def nearest_landmark(lat, lon) -> str:
        return min(names, key=lambda k: haversine_m(lat, lon, *LANDMARKS[k]))

    attempts = 0
    while len(routes) < n_routes and attempts < n_routes * 50:
        attempts += 1
        a, b = rng.sample(names, 2)
        dist = haversine_m(*LANDMARKS[a], *LANDMARKS[b])
        pair = frozenset((a, b))
        if not 5_000 <= dist <= 30_000 or (pair in used and attempts < n_routes * 25):
            continue
        used.add(pair)
        (la0, lo0), (la1, lo1) = LANDMARKS[a], LANDMARKS[b]
        off = rng.uniform(-0.18, 0.18)
        mid = ((la0 + la1) / 2 - (lo1 - lo0) * off, (lo0 + lo1) / 2 + (la1 - la0) * off)
        line = Polyline(_bezier(LANDMARKS[a], LANDMARKS[b], mid))
        sids, sdists = [], []
        d = 0.0
        while d <= line.length:
            lat, lon = line.point_at(d)
            key = (round(lat / 0.001), round(lon / 0.001))  # ~100 m snapping -> shared stops
            sid = grid.get(key)
            if sid is None:
                sid = f"S{len(stops) + 1:04d}"
                grid[key] = sid
                stops[sid] = (f"{nearest_landmark(lat, lon)} #{len(stops) + 1}", lat, lon)
            if not sids or sids[-1] != sid:
                sids.append(sid)
                sdists.append(d)
            d += STOP_SPACING_M
        nbins = int(line.length // BIN_M) + 2
        seg = [rng.uniform(0.8, 1.15) for _ in range(nbins)]
        for _ in range(3):  # persistent bottlenecks (junctions, bridges)
            c = rng.randrange(2, max(3, nbins - 2))
            for j in range(c, min(nbins, c + 2)):
                seg[j] = rng.uniform(0.3, 0.45)
        rid = f"R{101 + len(routes)}"
        routes.append(SimRoute(rid, str(101 + len(routes)), f"{a} - {b}", line, sids, sdists, seg))
    return Network(routes, stops)


def write_gtfs_zip(net: Network, path: str | Path) -> None:
    """Write a spec-conformant GTFS static feed for the network."""

    def csv_bytes(header: list[str], rows) -> bytes:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(header)
        w.writerows(rows)
        return buf.getvalue().encode()

    def hms(sec: float) -> str:
        sec = int(sec)
        return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"

    routes = [(r.route_id, r.short_name, r.long_name, 3) for r in net.routes]
    stops = [(sid, n, f"{la:.6f}", f"{lo:.6f}") for sid, (n, la, lo) in net.stops.items()]
    trips, shapes, stop_times = [], [], []
    for ri, r in enumerate(net.routes):
        for d in (0, 1):
            line, sids, sdists = net.direction(ri, d)
            shape_id = f"{r.route_id}-{d}"
            head = r.long_name.split(" - ")[1 - d]
            shapes += [(shape_id, f"{la:.6f}", f"{lo:.6f}", i + 1) for i, (la, lo) in enumerate(line.pts)]
            for k in range(TRIPS_PER_PATTERN):
                tid = f"{r.route_id}-{d}-{k}"
                trips.append((r.route_id, "WK", tid, head, d, shape_id))
                t0 = 6 * 3600 + k * 1800
                for i, (sid, sd) in enumerate(zip(sids, sdists, strict=True)):
                    t = t0 + sd / 6.0
                    stop_times.append((tid, hms(t), hms(t), sid, i + 1))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "agency.txt",
            csv_bytes(
                ["agency_id", "agency_name", "agency_url", "agency_timezone"],
                [("SIM", "Simulated Delhi Transit", "https://example.invalid", "Asia/Kolkata")],
            ),
        )
        zf.writestr("routes.txt", csv_bytes(["route_id", "route_short_name", "route_long_name", "route_type"], routes))
        zf.writestr("stops.txt", csv_bytes(["stop_id", "stop_name", "stop_lat", "stop_lon"], stops))
        zf.writestr(
            "trips.txt",
            csv_bytes(["route_id", "service_id", "trip_id", "trip_headsign", "direction_id", "shape_id"], trips),
        )
        zf.writestr("shapes.txt", csv_bytes(["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"], shapes))
        zf.writestr(
            "stop_times.txt",
            csv_bytes(["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"], stop_times),
        )
        zf.writestr(
            "calendar.txt",
            csv_bytes(
                [
                    "service_id",
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                    "start_date",
                    "end_date",
                ],
                [("WK", 1, 1, 1, 1, 1, 1, 1, "20200101", "20991231")],
            ),
        )


# ------------------------------------------------------------------ fleet


def congestion(ts: float) -> float:
    """Multiplier on free-flow speed by time of day (IST): 1.0 = free flow."""
    local = (ts + 19_800) % 86_400 / 3_600
    weekend = hour_bucket(ts) >= 24
    peak = 0.5 * math.exp(-(((local - 9.0) / 1.5) ** 2)) + 0.5 * math.exp(-(((local - 18.0) / 1.8) ** 2))
    f = 1.0 - (0.5 if weekend else 1.0) * peak
    if local >= 23 or local < 5:
        f += 0.15
    return max(0.3, f)


@dataclass
class SimBus:
    vid: str
    ri: int
    d: int
    k: int
    dist: float
    stop_i: int
    dwell: float = 0.0
    speed: float = 0.0


class FleetSim:
    FREE_FLOW = 10.5  # m/s

    def __init__(self, net: Network, n_vehicles: int, seed: int = 7, ts0: float | None = None):
        self.net = net
        self.rng = random.Random(seed)
        self.ts = ts0 if ts0 is not None else time.time()
        self.incidents: list[tuple[int, int, int, float, float]] = []  # ri, d, bin, factor, ends
        self.next_incident = self.ts + self.rng.expovariate(1 / 2400)
        self.buses: list[SimBus] = []
        for i in range(n_vehicles):
            ri = i % len(net.routes)
            d = self.rng.randrange(2)
            line, sids, sdists = net.direction(ri, d)
            dist = self.rng.uniform(0, line.length * 0.95)
            stop_i = next((j for j, sd in enumerate(sdists) if sd > dist), len(sdists))
            self.buses.append(
                SimBus(f"DL1PC{1000 + i:04d}", ri, d, self.rng.randrange(TRIPS_PER_PATTERN), dist, stop_i)
            )

    def _advance(self, b: SimBus, h: float, ts: float) -> None:
        line, _sids, sdists = self.net.direction(b.ri, b.d)
        if b.dwell > 0:
            b.dwell -= h
            b.speed = 0.0
            return
        seg = self.net.routes[b.ri].seg_factor
        bi = min(int((b.dist if b.d == 0 else line.length - b.dist) // BIN_M), len(seg) - 1)
        inc = 1.0
        db = int(b.dist // BIN_M)
        for ri, d, ib, f, _end in self.incidents:
            if ri == b.ri and d == b.d and ib <= db < ib + 3:
                inc = f
        v = self.FREE_FLOW * congestion(ts) * seg[bi] * inc * self.rng.lognormvariate(0, 0.12)
        b.speed = max(0.5, v)
        b.dist += b.speed * h
        if b.stop_i < len(sdists) and b.dist >= sdists[b.stop_i]:
            b.stop_i += 1
            if self.rng.random() < 0.85:
                b.dwell = self.rng.uniform(6, 25) * (1.5 if congestion(ts) < 0.7 else 1.0)
        if b.dist >= line.length:  # terminus: turn around
            b.d, b.dist, b.stop_i = 1 - b.d, 0.0, 0
            b.k = (b.k + 1) % TRIPS_PER_PATTERN
            b.dwell = self.rng.uniform(30, 90)

    def step(self, ts: float) -> list[Vehicle]:
        """Advance the fleet to absolute time `ts`, returning the position reports."""
        dt = max(0.0, ts - self.ts)
        while self.next_incident <= ts:  # unpredictable incidents: ~every 40 min, 25-45 min long
            ri = self.rng.randrange(len(self.net.routes))
            nb = int(self.net.routes[ri].line.length // BIN_M)
            self.incidents.append(
                (
                    ri,
                    self.rng.randrange(2),
                    self.rng.randrange(1, max(2, nb - 3)),
                    self.rng.uniform(0.15, 0.3),
                    self.next_incident + self.rng.uniform(1500, 2700),
                )
            )
            self.next_incident += self.rng.expovariate(1 / 2400)
        self.incidents = [i for i in self.incidents if i[4] > ts]
        sub = max(1, math.ceil(dt / 15.0))
        h = dt / sub
        for s in range(sub):
            t = self.ts + (s + 1) * h
            for b in self.buses:
                self._advance(b, h, t)
        self.ts = ts
        out = []
        for b in self.buses:
            if self.rng.random() < 0.03:  # AVL dropout
                continue
            line, _sids, _ = self.net.direction(b.ri, b.d)
            lat, lon = line.point_at(b.dist)
            lat += self.rng.gauss(0, 3.5e-5)  # ~4 m GPS noise
            lon += self.rng.gauss(0, 3.5e-5)
            r = self.net.routes[b.ri]
            out.append(
                Vehicle(
                    id=b.vid,
                    lat=lat,
                    lon=lon,
                    ts=int(ts),
                    trip_id=f"{r.route_id}-{b.d}-{b.k}",
                    route_id=r.route_id,
                    bearing=line.heading_at(b.dist),
                    speed=b.speed,
                )
            )
        return out


async def sim_loop(sim: FleetSim, bus: LocalBus, interval_s: float, state: dict) -> None:
    while True:
        vehicles = sim.step(time.time())
        await bus.publish(vehicles)
        state["last_ok"] = time.time()
        state["last_count"] = len(vehicles)
        await asyncio.sleep(interval_s)
