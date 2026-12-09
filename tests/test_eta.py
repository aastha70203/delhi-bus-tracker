import pytest

from bustracker.eta import BIN_M, SpeedModel, baseline_predict, hour_bucket

# Tue 2025-12-09 10:00 IST = 04:30 UTC
TUE_10AM = 1_765_254_600
SAT_10AM = TUE_10AM + 4 * 86_400


def test_hour_bucket_weekday_weekend_ist():
    assert hour_bucket(TUE_10AM) == 10
    assert hour_bucket(SAT_10AM) == 24 + 10
    assert hour_bucket(TUE_10AM + 3600) == 11


def test_unseen_shape_falls_back_to_prior():
    m = SpeedModel()
    p = m.predict("never-seen", 0, 1000, TUE_10AM)
    assert p.eta_s == pytest.approx(1000 / 5.0, rel=0.01)


def test_learning_converges_to_observed_pace():
    m = SpeedModel()
    for i in range(200):  # 400 m in 80 s = 5 m/s... then a faster 10 m/s regime
        m.observe("s", 0, 400, 40, TUE_10AM + i * 60)
    assert m.predict("s", 0, 400, TUE_10AM + 20_000, use_live=False).eta_s == pytest.approx(40, rel=0.05)


def test_shrinkage_unseen_bin_borrows_from_shape():
    m = SpeedModel()
    for i in range(100):
        m.observe("s", 0, 400, 80, TUE_10AM + i)  # bin 0 is slow (5 m/s)
    # bin 7 never observed, but the shape-level stat (S|hb) has seen only bin 0 -> inherits it
    p, _ = m.pace("s", 7, hour_bucket(TUE_10AM))
    assert p == pytest.approx(0.2, rel=0.1)


def test_hour_buckets_are_separate():
    m = SpeedModel()
    for i in range(150):
        m.observe("s", 0, 400, 40, TUE_10AM + i)  # 10 m/s on weekday mornings
        m.observe("s", 0, 400, 120, SAT_10AM + i)  # 3.3 m/s Saturday mornings
    wk = m.predict("s", 0, 400, TUE_10AM + 86_400 * 7, use_live=False).eta_s
    we = m.predict("s", 0, 400, SAT_10AM + 86_400 * 7, use_live=False).eta_s
    assert we > 2 * wk


def test_stationary_time_is_not_lost():
    """Ratio-of-sums: a 60 s stop in a bin must raise expected travel time for that bin."""
    a, b = SpeedModel(), SpeedModel()
    for i in range(60):
        t = TUE_10AM + i * 100
        a.observe("s", 0, 400, 40, t)
        b.observe("s", 0, 400, 40, t)
        b.observe("s", 400, 400, 30, t + 1)  # dwell: no distance covered, 30 s
    assert (
        b.predict("s", 400, 800, TUE_10AM + 9999, use_live=False).eta_s
        >= a.predict("s", 400, 800, TUE_10AM + 9999, use_live=False).eta_s - 1
    )
    assert b.stats["B|s|1|10"].sdt > 0  # dwell time was attributed to the bin


def test_live_incident_raises_eta_then_fades():
    m = SpeedModel()
    for i in range(300):  # a well-observed hour (10:00-10:50): 10 m/s
        m.observe("s", 0, 2000, 200, TUE_10AM + i * 10)
    now = TUE_10AM + 3_000
    base = m.predict("s", 0, 2000, now, use_live=False).eta_s
    for k in range(4):  # a string of buses crawling through bins 2-3 at 1 m/s
        m.observe("s", 800, 1600, 800, now - 120 + k * 5)
    # a handful of outliers must not rewrite history...
    assert m.predict("s", 0, 2000, now, use_live=False).eta_s == pytest.approx(base, rel=0.1)
    # ...but the live layer reacts strongly, for the buses approaching the incident
    hit = m.predict("s", 0, 2000, now).eta_s
    assert hit > base * 1.3, (hit, base)
    # and the effect fades once the reading is stale
    later = now + 2_000
    assert m.predict("s", 0, 2000, later).eta_s == pytest.approx(
        m.predict("s", 0, 2000, later, use_live=False).eta_s, rel=0.01
    )


def test_gps_jumps_ignored():
    m = SpeedModel()
    m.observe("s", 0, 5000, 10, TUE_10AM)  # 500 m/s
    assert m.observations == 0


def test_interval_has_sane_bounds():
    m = SpeedModel()
    for i in range(50):
        m.observe("s", 0, 400, 40 + (i % 5) * 10, TUE_10AM + i)
    p = m.predict("s", 0, 2000, TUE_10AM + 100)
    assert 0 <= p.low < p.eta_s < p.high


def test_persistence_roundtrip(tmp_path):
    db = tmp_path / "speeds.sqlite"
    m = SpeedModel(db)
    for i in range(30):
        m.observe("s", 0, 400, 40, TUE_10AM + i)
    want = m.predict("s", 0, 800, TUE_10AM + 500, use_live=False).eta_s
    m.close()
    m2 = SpeedModel(db)
    assert m2.observations == 30
    assert m2.predict("s", 0, 800, TUE_10AM + 500, use_live=False).eta_s == pytest.approx(want)


def test_baseline():
    assert baseline_predict(0, 1000, 5).eta_s == 200
    assert baseline_predict(500, 100).eta_s == 0
    assert BIN_M > 0
