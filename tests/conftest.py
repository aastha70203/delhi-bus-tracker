import pytest

from bustracker.gtfs_static import StaticData, load_gtfs_zip
from bustracker.simulator import build_network, write_gtfs_zip

BBOX = (76.6, 28.0, 77.9, 29.2)


@pytest.fixture(scope="session")
def net():
    return build_network(8, seed=3)


@pytest.fixture(scope="session")
def static(tmp_path_factory, net):
    d = tmp_path_factory.mktemp("gtfs")
    write_gtfs_zip(net, d / "g.zip")
    load_gtfs_zip(d / "g.zip", d / "s.sqlite")
    return StaticData(d / "s.sqlite")
