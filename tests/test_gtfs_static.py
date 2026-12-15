import csv
import io
import zipfile

import pytest

from bustracker.gtfs_static import StaticData, load_gtfs_zip


def test_load_and_query(static, net):
    c = static.counts()
    assert c["routes"] == len(net.routes) and c["patterns"] == 2 * len(net.routes)
    pid = static.pattern_id_for_trip("R101-0-0")
    p = static.pattern(pid)
    assert p.route_id == "R101" and len(p.stops) > 5
    dists = [s.dist for s in p.stops]
    assert dists == sorted(dists), "stop distances must be non-decreasing along the trip"
    assert dists[-1] <= p.line.length + 50
    # trips of the same pattern share it
    assert static.pattern_id_for_trip("R101-0-3") == pid
    assert static.pattern_id_for_trip("nope") is None


def test_stops_and_serving_patterns(static):
    s = static.stops_in_bbox(76.9, 28.4, 77.5, 28.9)
    assert s
    serving = static.patterns_serving_stop(s[0]["stop_id"])
    assert serving and all(isinstance(x[2], float) for x in serving)


def _zip(tmp_path, with_shapes: bool):
    def w(rows):
        b = io.StringIO()
        csv.writer(b).writerows(rows)
        return b.getvalue()

    z = tmp_path / "f.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(
            "stops.txt",
            w(
                [
                    ["stop_id", "stop_name", "stop_lat", "stop_lon"],
                    ["a", "A", 28.60, 77.20],
                    ["b", "B", 28.60, 77.22],
                    ["c", "C", 28.61, 77.23],
                    ["bad", "Bad", "x", "y"],
                ]
            ),
        )
        zf.writestr("routes.txt", w([["route_id", "route_short_name", "route_long_name"], ["r", "1", "One"]]))
        zf.writestr(
            "trips.txt",
            w(
                [
                    ["route_id", "service_id", "trip_id", "trip_headsign", "shape_id"],
                    ["r", "s", "t1", "C", "sh" if with_shapes else ""],
                ]
            ),
        )
        zf.writestr(
            "stop_times.txt",
            w([["trip_id", "stop_id", "stop_sequence"], ["t1", "c", 3], ["t1", "a", 1], ["t1", "b", 2]]),
        )  # unsorted
        if with_shapes:
            zf.writestr(
                "shapes.txt",
                w(
                    [
                        ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
                        ["sh", 28.60, 77.20, 1],
                        ["sh", 28.60, 77.22, 2],
                        ["sh", 28.61, 77.23, 3],
                    ]
                ),
            )
    return z


def test_loader_handles_unsorted_stop_times_and_bad_rows(tmp_path):
    load_gtfs_zip(_zip(tmp_path, True), tmp_path / "db.sqlite")
    sd = StaticData(tmp_path / "db.sqlite")
    p = sd.pattern_for_trip("t1")
    assert [s.stop_id for s in p.stops] == ["a", "b", "c"]
    assert sd.stop("bad") is None


def test_loader_synthesises_shape_when_missing(tmp_path):
    load_gtfs_zip(_zip(tmp_path, False), tmp_path / "db.sqlite")
    p = StaticData(tmp_path / "db.sqlite").pattern_for_trip("t1")
    assert p.shape_key.startswith("synth:") and p.line.length > 1000


def test_prebuilt_database_roundtrip_and_schema_guard(static, tmp_path):
    import sqlite3

    from bustracker.gtfs_static import (
        SCHEMA_VERSION,
        StaticData,
        export_prebuilt_db,
        install_prebuilt_db,
        sniff_static_file,
    )

    gz = tmp_path / "s.sqlite.gz"
    export_prebuilt_db(static.db_path, gz)
    assert sniff_static_file(gz) == "sqlite-gz"
    counts = install_prebuilt_db(gz, tmp_path / "out" / "static.sqlite")
    assert counts["routes"] == static.counts()["routes"]
    copy = StaticData(tmp_path / "out" / "static.sqlite")
    assert copy.counts() == static.counts() and len(copy.all_stops()) == len(static.all_stops())

    old = tmp_path / "old.sqlite"
    old.write_bytes((tmp_path / "out" / "static.sqlite").read_bytes())
    con = sqlite3.connect(old)
    con.execute("UPDATE meta SET value='0' WHERE key='schema'")
    con.commit()
    con.close()
    with pytest.raises(RuntimeError, match="schema"):
        install_prebuilt_db(old, tmp_path / "x.sqlite")
    assert SCHEMA_VERSION


def test_route_search_matches_numbers_the_way_riders_type_them(static):
    rows = static.routes()
    name = rows[0]["short_name"]
    assert any(r["route_id"] == rows[0]["route_id"] for r in static.search_routes(name))
    assert any(r["route_id"] == rows[0]["route_id"] for r in static.routes_for_number(name))
    assert static.search_routes("zzzz-nope") == []
    # a shorter number must not pull in a longer one ("1" is not "10x")
    for r in static.routes_for_number(name[:1]):
        assert not r["short_name"][1:2].isdigit()
