"""ETA model: historical segment speeds + a decaying real-time residual.

Why *pace* (seconds per metre) and not speed?
    Travel time is additive in pace, so the mean of observed paces is an unbiased estimate
    of expected travel time over a segment. Averaging speeds (m/s) is biased towards the
    fast observations (Jensen's inequality) and over-promises arrivals.

Estimation
    Every route shape is split into BIN_M-long bins. From consecutive GPS pings of the same
    vehicle we observe the pace across the bins it just covered. Observations are
    aggregated at four nested levels, from coarse to fine:

        G              all buses, all times
        G|hb           all buses in this hour-bucket (day-type x hour, IST)
        S|hb           this shape in this hour-bucket
        B|hb           this exact bin in this hour-bucket

    The estimate for a bin is computed top-down with shrinkage: at every level the level's
    sample mean is blended with the estimate inherited from its parent,
        est = (n * mean + K * parent) / (n + K)
    so a never-seen bin falls back gracefully to the shape, then the city, then a prior,
    while a well-observed bin converges to its own history.

    Dwell time at stops is *not* modelled separately: observed pace already contains it.

Live segment state (real-time residual)
    A bus can only feel congestion once it is inside it, so a per-bus correction cannot warn
    the buses *behind* it. Instead every observation also feeds a shared, decaying pool per
    bin of  (observed time, historically-expected time)  for recent passes. The live ratio is
        r = (obs + C) / (exp + C)
    where C pseudo-seconds shrink thin evidence towards 1 (one dwelling bus is noise; several
    slow passes are an incident). A bin's pace is scaled by  1 + w * (r - 1)  with
    w = exp(-age / LIVE_TAU_S), age being how stale the reading will be when the bus is
    expected to reach that bin: fresh incidents move near-term ETAs a lot, old or
    far-future ones fade back to history.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

BIN_M = 400.0
K_SHRINK = 1.5  # pseudo-observations given to the parent estimate (tuned by `bustracker backtest`)
N_CAP = 400  # cap on n so the mean keeps adapting to regime changes
PRIOR_PACE = 1 / 5.0  # 18 km/h expressed as s/m – a typical Delhi bus average
PRIOR_SD_FRAC = 0.7
MIN_SPEED = 0.7  # m/s; observations slower than this are clamped
MAX_SPEED = 25.0  # m/s; faster is GPS noise
IST_OFFSET_S = 19_800
LIVE_TAU_S = 600.0  # e-folding time of a live reading's influence
LIVE_MAX_AGE_S = 1_800.0
LIVE_SHRINK_S = 300.0  # pseudo-seconds pulling the live ratio towards 1 (tuned by backtest)
LIVE_RATIO_BOUNDS = (0.5, 5.0)
CORRELATION_INFLATION = 1.6  # adjacent segments are positively correlated


def hour_bucket(ts: float) -> int:
    """0..47: weekday(0)/weekend(1) * 24 + local hour (India has no DST)."""
    local = ts + IST_OFFSET_S
    days = int(local // 86_400)
    dow = (days + 3) % 7  # 1970-01-01 was a Thursday -> Monday=0
    hour = int(local % 86_400 // 3_600)
    return (24 if dow >= 5 else 0) + hour


@dataclass(slots=True)
class Stat:
    """Pace as a ratio of sums: mean pace = sum(time) / sum(distance).

    This is the unbiased estimator of expected travel time per metre: long fast stretches
    and short stationary intervals (queueing, dwelling) are each weighted by what they
    contribute to the journey. Sums decay exponentially once n reaches N_CAP so the
    estimate keeps tracking regime changes (new roadworks, seasonal traffic).
    """

    n: int = 0
    sdt: float = 0.0
    sdist: float = 0.0
    var: float = 0.0  # variance of per-observation pace (moving observations only)
    nv: int = 0
    dirty: bool = False

    @property
    def mean(self) -> float:
        return self.sdt / self.sdist if self.sdist > 0 else PRIOR_PACE

    def add(self, dt: float, dist: float) -> None:
        if self.n >= N_CAP:
            decay = 1.0 - 1.0 / N_CAP
            self.sdt *= decay
            self.sdist *= decay
        else:
            self.n += 1
        self.sdt += dt
        self.sdist += dist
        if dist >= 5.0:
            x = dt / dist
            self.nv = min(self.nv + 1, N_CAP)
            self.var += ((x - self.mean) ** 2 - self.var) / self.nv
        self.dirty = True


@dataclass(slots=True)
class Prediction:
    eta_s: float
    sd_s: float

    @property
    def low(self) -> float:
        return max(0.0, self.eta_s - 1.28 * self.sd_s)  # ~80% interval

    @property
    def high(self) -> float:
        return self.eta_s + 1.28 * self.sd_s


class SpeedModel:
    def __init__(self, db_path: str | Path | None = None):
        self.stats: dict[str, Stat] = {}
        self.observations = 0
        self.live: dict[tuple[str, int], list[float]] = {}  # (shape, bin) -> [obs_s, exp_s, ts]
        self.db_path = Path(db_path) if db_path else None
        self._con: sqlite3.Connection | None = None
        if self.db_path:
            self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        assert self.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.db_path, check_same_thread=False)
        self._con.execute(
            "CREATE TABLE IF NOT EXISTS pace2("
            "k TEXT PRIMARY KEY, n INTEGER, sdt REAL, sdist REAL, var REAL, nv INTEGER)"
        )
        self._con.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v REAL)")
        for k, n, sdt, sdist, var, nv in self._con.execute("SELECT k, n, sdt, sdist, var, nv FROM pace2"):
            self.stats[k] = Stat(n, sdt, sdist, var, nv)
        row = self._con.execute("SELECT v FROM meta WHERE k='observations'").fetchone()
        self.observations = int(row[0]) if row else 0
        log.info("speed model: %d stats, %d observations restored", len(self.stats), self.observations)

    def flush(self) -> int:
        """Write dirty stats to SQLite. Returns number of rows written."""
        if not self._con:
            return 0
        rows = []
        for k, s in self.stats.items():
            if s.dirty:
                rows.append((k, s.n, s.sdt, s.sdist, s.var, s.nv))
                s.dirty = False
        if rows:
            self._con.executemany("INSERT OR REPLACE INTO pace2 VALUES (?,?,?,?,?,?)", rows)
        self._con.execute("INSERT OR REPLACE INTO meta VALUES ('observations', ?)", (self.observations,))
        self._con.commit()
        return len(rows)

    def close(self) -> None:
        if self._con:
            self.flush()
            self._con.close()
            self._con = None

    # ------------------------------------------------------------ learning
    @staticmethod
    def _keys(shape: str, b: int, hb: int) -> tuple[str, str, str, str]:
        return "G", f"G|{hb}", f"S|{shape}|{hb}", f"B|{shape}|{b}|{hb}"

    def observe(self, shape: str, d0: float, d1: float, dt: float, ts: float) -> None:
        """Record that a bus covered [d0, d1] metres of `shape` in `dt` seconds, ending at ts."""
        dist = d1 - d0
        if dt < 1.0:
            return
        if dist < 5.0:
            if dt < 15.0:
                return  # stationary for a while is informative: queueing or dwelling
        elif dist / dt > MAX_SPEED:
            return  # GPS jump
        hb = hour_bucket(ts)
        b0, b1 = int(d0 // BIN_M), int(d1 // BIN_M)
        moving = dist >= 5.0
        for b in range(b0, b1 + 1):
            overlap = max(min(d1, (b + 1) * BIN_M) - max(d0, b * BIN_M), 0.0) if moving else 0.0
            bdt = dt * overlap / dist if moving else dt
            for k in self._keys(shape, b, hb)[2:]:
                self.stats.setdefault(k, Stat()).add(bdt, overlap)
            # Live pool: observed vs historically expected time (read *before* absorbing).
            exp_t = overlap * self.pace(shape, b, hb)[0]
            lv = self.live.get((shape, b))
            if lv is not None and 0 <= ts - lv[2] < LIVE_MAX_AGE_S:
                f = math.exp(-(ts - lv[2]) / LIVE_TAU_S)
                lv[0], lv[1], lv[2] = lv[0] * f + bdt, lv[1] * f + exp_t, ts
            else:
                self.live[(shape, b)] = [bdt, exp_t, ts]
        for k in self._keys(shape, b0, hb)[:2]:
            self.stats.setdefault(k, Stat()).add(dt, dist)
        self.observations += 1
        if len(self.live) > 200_000:  # bound memory: drop stale readings
            self.live = {k: v for k, v in self.live.items() if ts - v[1] < LIVE_MAX_AGE_S}

    # ------------------------------------------------------------ inference
    def pace(self, shape: str, b: int, hb: int) -> tuple[float, float]:
        """(mean pace s/m, pace sd) for a bin, via top-down shrinkage."""
        mean, var = PRIOR_PACE, (PRIOR_PACE * PRIOR_SD_FRAC) ** 2
        for k in self._keys(shape, b, hb):
            s = self.stats.get(k)
            if s is None or s.sdist <= 0:
                continue
            w = s.n / (s.n + K_SHRINK)
            mean = w * s.mean + (1 - w) * mean
            var = w * s.var + (1 - w) * var
        return mean, math.sqrt(max(var, 1e-12))

    def predict(self, shape: str, from_dist: float, to_dist: float, ts: float, use_live: bool = True) -> Prediction:
        """Expected travel time from `from_dist` to `to_dist` along `shape`, starting at ts."""
        if to_dist <= from_dist:
            return Prediction(0.0, 0.0)
        t = var = 0.0
        d = from_dist
        live = self.live if use_live else {}
        while d < to_dist:
            b = int(d // BIN_M)
            end = min((b + 1) * BIN_M, to_dist)
            seg = end - d
            p, sd = self.pace(shape, b, hour_bucket(ts + t))
            lv = live.get((shape, b))
            if lv is not None:
                age = ts + t - lv[2]
                if 0 <= age < LIVE_MAX_AGE_S:
                    lo, hi = LIVE_RATIO_BOUNDS
                    ratio = max(lo, min(hi, (lv[0] + LIVE_SHRINK_S) / (lv[1] + LIVE_SHRINK_S)))
                    p *= 1.0 + math.exp(-age / LIVE_TAU_S) * (ratio - 1.0)
            t += seg * p
            var += (seg * sd) ** 2
            d = end
        return Prediction(t, math.sqrt(var * CORRELATION_INFLATION))


def baseline_predict(from_dist: float, to_dist: float, speed_mps: float = 5.0) -> Prediction:
    """Naive constant-speed ETA, used as the benchmark the model must beat."""
    return Prediction(max(0.0, to_dist - from_dist) / speed_mps, 0.0)
