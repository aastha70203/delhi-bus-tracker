"""Prequential ETA backtest on the simulator.

Trains on `train_days` weekdays of simulated traffic, then keeps simulating and, for every
bus, records ETA predictions for its next stops. When the bus actually reaches a stop
(interpolated from GPS), the error of three predictors is logged:

    baseline  constant 18 km/h
    history   hierarchical historical pace only
    full      history + live segment state (what the API serves)
"""

from __future__ import annotations

import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .eta import SpeedModel, baseline_predict
from .gtfs_static import StaticData, load_gtfs_zip
from .pipeline import Pipeline
from .simulator import FleetSim, build_network, write_gtfs_zip
from .state import VehicleStore

IST = timezone(timedelta(hours=5, minutes=30))
BUCKETS = [(60, 120, "1-2 min"), (120, 300, "2-5 min"), (300, 600, "5-10 min")]


@dataclass
class Result:
    n: int
    mae: dict[str, float]
    by_horizon: dict[str, dict[str, float]]
    observations: int

    def table(self) -> str:
        lines = [f"samples={self.n}  model observations={self.observations}", ""]
        lines.append(f"{'horizon':<10}{'baseline':>10}{'history':>10}{'full':>10}   (MAE, seconds)")
        for label, m in self.by_horizon.items():
            lines.append(f"{label:<10}{m['baseline']:>10.1f}{m['history']:>10.1f}{m['full']:>10.1f}")
        lines.append(
            f"{'overall':<10}{self.mae['baseline']:>10.1f}{self.mae['history']:>10.1f}{self.mae['full']:>10.1f}"
        )
        return "\n".join(lines)


def run_backtest(
    train_days: int = 1,
    eval_hours: tuple[int, int] = (8, 11),
    vehicles: int = 120,
    routes: int = 24,
    seed: int = 7,
    train_step: int = 60,
    eval_step: int = 15,
) -> Result:
    # Start on a Monday 00:00 IST; evaluate on the following weekday.
    t0 = datetime(2025, 12, 1, 0, 0, tzinfo=IST).timestamp()
    t_eval0 = t0 + train_days * 86_400 + eval_hours[0] * 3600
    t_eval1 = t0 + train_days * 86_400 + eval_hours[1] * 3600

    with tempfile.TemporaryDirectory() as d:
        net = build_network(routes, seed)
        write_gtfs_zip(net, Path(d) / "g.zip")
        load_gtfs_zip(Path(d) / "g.zip", Path(d) / "s.sqlite")
        static = StaticData(Path(d) / "s.sqlite")
        model = SpeedModel()
        pipe = Pipeline(VehicleStore(7), static, model, (76.6, 28.0, 77.9, 29.2))
        sim = FleetSim(net, vehicles, seed, t0)

        ts = t0
        while ts < t_eval0:
            ts += train_step
            pipe.process(sim.step(ts))

        pending: dict[tuple, tuple[float, float, float, float]] = {}
        errs: dict[str, list[tuple[float, float]]] = defaultdict(list)  # method -> (horizon, |err|)
        while ts < t_eval1:
            ts += eval_step
            before = {vid: (t.dist, t.ts, t.pattern_id) for vid, t in pipe.tracks.items()}
            pipe.process(sim.step(ts))
            for vid, tr in pipe.tracks.items():
                pat = static.pattern(tr.pattern_id)
                if pat is None:
                    continue
                b = before.get(vid)
                if b and b[2] == tr.pattern_id and tr.dist > b[0]:
                    d0, t_prev, _ = b
                    for key in [
                        k for k in pending if k[0] == vid and k[1] == tr.pattern_id and pat.stops[k[2]].dist <= tr.dist
                    ]:
                        made, p_base, p_hist, p_full = pending.pop(key)
                        frac = (pat.stops[key[2]].dist - d0) / (tr.dist - d0)
                        actual = t_prev + frac * (tr.ts - t_prev)
                        h = actual - made
                        if 60 <= h < 600:
                            errs["baseline"].append((h, abs(made + p_base - actual)))
                            errs["history"].append((h, abs(made + p_hist - actual)))
                            errs["full"].append((h, abs(made + p_full - actual)))
                for k in [k for k in pending if k[0] == vid and k[1] != tr.pattern_id]:
                    del pending[k]
                nxt = [i for i, s in enumerate(pat.stops) if s.dist > tr.dist][:4]
                for i in nxt:
                    key = (vid, tr.pattern_id, i)
                    if key in pending:
                        continue
                    sd = pat.stops[i].dist
                    pending[key] = (
                        float(tr.ts),
                        baseline_predict(tr.dist, sd, 5.0).eta_s,
                        model.predict(tr.shape_key, tr.dist, sd, tr.ts, use_live=False).eta_s,
                        model.predict(tr.shape_key, tr.dist, sd, tr.ts).eta_s,
                    )

        n = len(errs["full"])
        mae = {k: (sum(e for _, e in v) / len(v) if v else float("nan")) for k, v in errs.items()}
        by_h: dict[str, dict[str, float]] = {}
        for lo, hi, label in BUCKETS:
            by_h[label] = {}
            for k, v in errs.items():
                sel = [e for h, e in v if lo <= h < hi]
                by_h[label][k] = sum(sel) / len(sel) if sel else float("nan")
        return Result(n, mae, by_h, model.observations)
