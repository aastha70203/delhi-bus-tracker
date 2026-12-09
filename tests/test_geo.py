import pytest

from bustracker.geo import Polyline, bearing_deg, cell_of, cells_for_bbox, haversine_m


def test_haversine_known_distance():
    # Connaught Place -> India Gate is ~2.4 km
    d = haversine_m(28.6315, 77.2167, 28.6129, 77.2295)
    assert 2_000 < d < 2_800
    assert haversine_m(1, 1, 1, 1) == 0


def test_bearing_cardinals():
    assert bearing_deg(28, 77, 29, 77) == pytest.approx(0, abs=0.5)
    assert bearing_deg(28, 77, 28, 78) == pytest.approx(90, abs=1)


def test_polyline_project_and_point_at_roundtrip():
    line = Polyline([(28.60, 77.20), (28.60, 77.22), (28.62, 77.22)])
    for frac in (0.1, 0.5, 0.9):
        lat, lon = line.point_at(line.length * frac)
        d, off = line.project(lat, lon)
        assert d == pytest.approx(line.length * frac, abs=2)
        assert off < 1


def test_polyline_hint_disambiguates_out_and_back():
    # The route goes east then returns along (almost) the same road.
    line = Polyline([(28.60, 77.20), (28.60, 77.25), (28.6002, 77.25), (28.6002, 77.20)])
    out_pt = (28.60, 77.22)
    d_out, _ = line.project(*out_pt)
    # Pretend the bus is on the way back: hint says we're ~7.5 km along.
    back_pt = (28.6002, 77.22)
    d_back, _ = line.project(*back_pt, hint=line.length * 0.75)
    assert d_back > d_out + 4_000


def test_polyline_rejects_degenerate():
    with pytest.raises(ValueError):
        Polyline([(1, 1)])


def test_h3_cover_contains_points_inside_bbox():
    w, s, e, n = 77.15, 28.58, 77.28, 28.68
    cells = cells_for_bbox(w, s, e, n, 7, 1500)
    for lat, lon in [(s + 0.001, w + 0.001), (n - 0.001, e - 0.001), ((s + n) / 2, (w + e) / 2)]:
        assert cell_of(lat, lon, 7) in cells


def test_h3_cover_is_bounded_for_huge_viewports():
    cells = cells_for_bbox(60, 5, 100, 40, 7, 1500)  # sub-continent at city resolution
    assert 0 < len(cells) <= 1500
