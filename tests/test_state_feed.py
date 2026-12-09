from google.transit import gtfs_realtime_pb2

from bustracker.feed import parse_vehicle_positions
from bustracker.models import Vehicle
from bustracker.state import VehicleStore


def test_store_tracks_cell_moves_and_expiry():
    st = VehicleStore(7)
    v = Vehicle("a", 28.60, 77.20, 1000)
    assert st.upsert(v) is None
    c1 = v.cell
    v2 = Vehicle("a", 28.75, 77.35, 1010)
    assert st.upsert(v2) == c1
    assert c1 not in st.by_cell and v2.cell in st.by_cell
    assert [x.id for x in st.in_cells([v2.cell])] == ["a"]
    assert st.in_cells([v2.cell], {"nope"}) == []
    assert st.expire(now=1010 + 500, max_age_s=180)[0].id == "a"
    assert len(st) == 0 and not st.by_cell


def _feed() -> bytes:
    f = gtfs_realtime_pb2.FeedMessage()
    f.header.gtfs_realtime_version = "2.0"
    f.header.timestamp = 1_700_000_000
    e = f.entity.add()
    e.id = "1"
    e.vehicle.vehicle.id = "DL1PC0001"
    e.vehicle.trip.trip_id = "T1"
    e.vehicle.trip.route_id = "R1"
    e.vehicle.position.latitude = 28.61
    e.vehicle.position.longitude = 77.21
    e.vehicle.position.bearing = 90
    e.vehicle.position.speed = 5.5
    e.vehicle.timestamp = 1_699_999_990
    bad = f.entity.add()  # no position -> skipped
    bad.id = "2"
    bad.vehicle.vehicle.id = "X"
    zero = f.entity.add()  # 0,0 "null island" -> skipped
    zero.id = "3"
    zero.vehicle.vehicle.id = "Y"
    zero.vehicle.position.latitude = 0
    zero.vehicle.position.longitude = 0
    tu = f.entity.add()  # a TripUpdate-only entity -> skipped
    tu.id = "4"
    tu.trip_update.trip.trip_id = "T9"
    nots = f.entity.add()  # missing vehicle timestamp -> header timestamp
    nots.id = "5"
    nots.vehicle.vehicle.id = "NOTS"
    nots.vehicle.position.latitude = 28.5
    nots.vehicle.position.longitude = 77.1
    return f.SerializeToString()


def test_parse_vehicle_positions():
    vs = {v.id: v for v in parse_vehicle_positions(_feed())}
    assert set(vs) == {"DL1PC0001", "NOTS"}
    v = vs["DL1PC0001"]
    assert (v.trip_id, v.route_id, v.ts, v.bearing, v.speed) == ("T1", "R1", 1_699_999_990, 90, 5.5)
    assert vs["NOTS"].ts == 1_700_000_000 and vs["NOTS"].bearing is None


def test_parse_rejects_garbage():
    import pytest
    from google.protobuf.message import DecodeError

    with pytest.raises(DecodeError):
        parse_vehicle_positions(b"<html>502 bad gateway</html>")
