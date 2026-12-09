"""Stream processing: validate -> dedupe -> index -> map-match -> learn -> (later) predict."""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field

from . import metrics as M
from .eta import Prediction, SpeedModel
from .geo import bearing_deg, haversine_m
from .gtfs_static import Pattern, StaticData
from .models import Vehicle
from .state import VehicleStore

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Track:
    """Progress of one vehicle along its trip's pattern."""

    trip_id: str
    pattern_id: int
    shape_key: str
    dist: float
    ts: int
    # stop index -> predicted absolute arrival ts (for self-measured accuracy)
    pending: dict[int, float] = field(default_factory=dict)


@dataclass(slots=True)
class Update:
    vehicle: Vehicle
    old_cell: str | None


@dataclass(slots=True)
class Arrival:
    vehicle_id: str
    route_id: str
    route_name: str
    headsign: str
    eta_s: float
    eta_low_s: float
    eta_high_s: float
    distance_m: float
    stops_away: int


class Pipeline:
    def __init__(
        self,
        store: VehicleStore,
        static: StaticData | None,
        model: SpeedModel,
        geo_bbox: tuple[float, float, float, float],
    ):
        self.store = store
        self.static = static
        self.model = model
        self.bbox = geo_bbox
        self.tracks: dict[str, Track] = {}
        self.by_pattern: dict[int, set[str]] = {}
        self.errors: deque[float] = deque(maxlen=1000)  # signed (actual - predicted) seconds
        self.last_batch_wall: float = 0.0

    # ------------------------------------------------------------------ ingest
    def process(self, vehicles: list[Vehicle]) -> list[Update]:
        t0 = time.perf_counter()
        w, s, e, n = self.bbox
        out: list[Update] = []
        for v in vehicles:
            if not (s <= v.lat <= n and w <= v.lon <= e):
                M.DROPPED.labels("out_of_bounds").inc()
                continue
            prev = self.store.vehicles.get(v.id)
            if prev is not None and v.ts <= prev.ts:
                M.DROPPED.labels("stale").inc()
                continue
            if v.route_id is None and v.trip_id and self.static:
                pat = self.static.pattern_for_trip(v.trip_id)
                if pat:
                    v.route_id = pat.route_id
            if prev is not None and v.bearing is None:
                if haversine_m(prev.lat, prev.lon, v.lat, v.lon) > 8:
                    v.bearing = bearing_deg(prev.lat, prev.lon, v.lat, v.lon)
                else:
                    v.bearing = prev.bearing
            old_cell = self.store.upsert(v)
            self._track(v)
            out.append(Update(v, old_cell))
        self.last_batch_wall = time.time()
        M.BATCHES.inc()
        M.UPDATES.inc(len(out))
        M.VEHICLES.set(len(self.store))
        M.SPEED_OBS.set(self.model.observations)
        M.PIPELINE_SECONDS.observe(time.perf_counter() - t0)
        return out

    def expire(self, now: float, max_age_s: float) -> list[Vehicle]:
        gone = self.store.expire(now, max_age_s)
        for v in gone:
            self._drop_track(v.id)
        if gone:
            M.VEHICLES.set(len(self.store))
        return gone

    # ------------------------------------------------------------------ tracking
    def _drop_track(self, vid: str) -> None:
        tr = self.tracks.pop(vid, None)
        if tr:
            members = self.by_pattern.get(tr.pattern_id)
            if members:
                members.discard(vid)
                if not members:
                    del self.by_pattern[tr.pattern_id]

    def _track(self, v: Vehicle) -> None:
        if not self.static or not v.trip_id:
            return
        pattern = self.static.pattern_for_trip(v.trip_id)
        if pattern is None:
            return
        tr = self.tracks.get(v.id)
        if tr is not None and tr.pattern_id != pattern.pattern_id:
            self._drop_track(v.id)
            tr = None

        hint = tr.dist if tr else None
        dist, offset = pattern.line.project(v.lat, v.lon, hint=hint)
        if offset > 400:  # off-route (detour, depot run, GPS glitch): don't trust progress
            if tr:
                self._drop_track(v.id)
            return

        if tr is None:
            self.tracks[v.id] = Track(v.trip_id, pattern.pattern_id, pattern.shape_key, dist, v.ts)
            self.by_pattern.setdefault(pattern.pattern_id, set()).add(v.id)
            return

        dt = v.ts - tr.ts
        if dist < tr.dist - 100:  # restarted the loop / jumped backwards
            tr.dist, tr.ts, tr.pending = dist, v.ts, {}
            return
        dist = max(dist, tr.dist)
        if 3 <= dt <= 300:
            self._learn(tr, pattern, dist, v.ts, dt)
            self._score(tr, pattern, dist, v.ts)
        tr.trip_id, tr.dist, tr.ts = v.trip_id, dist, v.ts
        if 3 <= dt <= 300:
            self._record_prediction(tr, pattern)

    def _learn(self, tr: Track, pattern: Pattern, dist: float, ts: int, dt: float) -> None:
        self.model.observe(tr.shape_key, tr.dist, dist, dt, ts)

    # ------------------------------------------------------------------ accuracy monitor
    @staticmethod
    def _next_stop_idx(pattern: Pattern, dist: float) -> int | None:
        for i, st in enumerate(pattern.stops):
            if st.dist > dist + 1:
                return i
        return None

    def _record_prediction(self, tr: Track, pattern: Pattern) -> None:
        i = self._next_stop_idx(pattern, tr.dist)
        if i is None or i in tr.pending:
            return
        pred = self.model.predict(tr.shape_key, tr.dist, pattern.stops[i].dist, tr.ts)
        if 45 <= pred.eta_s <= 400:  # only score useful horizons
            tr.pending[i] = tr.ts + pred.eta_s

    def _score(self, tr: Track, pattern: Pattern, new_dist: float, ts: int) -> None:
        if not tr.pending:
            return
        for i in [i for i in tr.pending if pattern.stops[i].dist <= new_dist]:
            predicted = tr.pending.pop(i)
            span = new_dist - tr.dist
            frac = 0.0 if span <= 0 else (pattern.stops[i].dist - tr.dist) / span
            actual = tr.ts + frac * (ts - tr.ts)
            err = actual - predicted
            self.errors.append(err)
            M.ETA_ABS_ERROR.observe(abs(err))

    def accuracy(self) -> dict:
        errs = list(self.errors)
        if not errs:
            return {"samples": 0}
        abs_e = sorted(abs(x) for x in errs)
        return {
            "samples": len(errs),
            "mae_s": round(sum(abs_e) / len(abs_e), 1),
            "median_abs_s": round(abs_e[len(abs_e) // 2], 1),
            "p90_abs_s": round(abs_e[int(len(abs_e) * 0.9)], 1),
            "bias_s": round(sum(errs) / len(errs), 1),
        }

    # ------------------------------------------------------------------ queries
    def _predict_stop(self, tr: Track, pattern: Pattern, stop_dist: float, now: float) -> Prediction:
        # Time already elapsed since the last ping is subtracted so ETAs count down smoothly.
        pred = self.model.predict(tr.shape_key, tr.dist, stop_dist, tr.ts)
        age = max(0.0, now - tr.ts)
        return Prediction(max(0.0, pred.eta_s - age), pred.sd_s)

    def arrivals_at_stop(self, stop_id: str, now: float | None = None, limit: int = 12) -> list[Arrival]:
        if not self.static:
            return []
        now = time.time() if now is None else now
        out: list[Arrival] = []
        for pid, _seq, stop_dist in self.static.patterns_serving_stop(stop_id):
            vids = self.by_pattern.get(pid)
            if not vids:
                continue
            pattern = self.static.pattern(pid)
            if pattern is None:
                continue
            route = self.static.route(pattern.route_id) or {}
            for vid in vids:
                tr = self.tracks[vid]
                if tr.dist > stop_dist:  # already passed
                    continue
                pred = self._predict_stop(tr, pattern, stop_dist, now)
                stops_away = sum(1 for s in pattern.stops if tr.dist < s.dist <= stop_dist)
                out.append(
                    Arrival(
                        vid,
                        pattern.route_id,
                        route.get("short_name") or pattern.route_id,
                        pattern.headsign,
                        round(pred.eta_s),
                        round(pred.low),
                        round(pred.high),
                        round(stop_dist - tr.dist),
                        stops_away,
                    )
                )
        out.sort(key=lambda a: a.eta_s)
        return out[:limit]

    def vehicle_detail(self, vid: str, now: float | None = None, max_stops: int = 15) -> dict | None:
        v = self.store.vehicles.get(vid)
        if v is None:
            return None
        now = time.time() if now is None else now
        detail: dict = {"vehicle": v.to_wire(), "trip_id": v.trip_id, "route_id": v.route_id}
        tr = self.tracks.get(vid)
        if not tr or not self.static:
            detail["tracked"] = False
            return detail
        pattern = self.static.pattern(tr.pattern_id)
        if pattern is None:
            detail["tracked"] = False
            return detail
        route = self.static.route(pattern.route_id) or {}
        upcoming = []
        for st in pattern.stops:
            if st.dist <= tr.dist:
                continue
            pred = self._predict_stop(tr, pattern, st.dist, now)
            upcoming.append(
                {
                    "stop_id": st.stop_id,
                    "name": st.name,
                    "lat": st.lat,
                    "lon": st.lon,
                    "eta_s": round(pred.eta_s),
                    "eta_low_s": round(pred.low),
                    "eta_high_s": round(pred.high),
                    "distance_m": round(st.dist - tr.dist),
                }
            )
            if len(upcoming) >= max_stops:
                break
        detail.update(
            tracked=True,
            route_name=route.get("short_name") or pattern.route_id,
            headsign=pattern.headsign,
            progress=round(tr.dist / pattern.line.length, 3) if pattern.line.length else 0,
            upcoming=upcoming,
            shape=[[round(lo, 5), round(la, 5)] for la, lo in pattern.line.pts],
        )
        return detail
