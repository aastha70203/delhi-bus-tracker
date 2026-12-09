from bustracker.backtest import run_backtest


def test_model_beats_constant_speed_baseline():
    r = run_backtest(train_days=1, eval_hours=(8, 10), vehicles=120, routes=12, seed=5)
    assert r.n > 500
    assert r.mae["history"] < 0.85 * r.mae["baseline"], r.table()
    # the live layer must never make things materially worse
    assert r.mae["full"] < 1.1 * r.mae["history"], r.table()
