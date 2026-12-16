"""Static GTFS: load a feed zip into SQLite, and serve it back at runtime.

Design notes
------------
* Trips with the same (shape, ordered stop list) are collapsed into one *pattern*; each
  pattern stores every stop's distance along the shape, pre-computed at load time. At
  runtime "how far is this bus from stop X" is then one subtraction.
* If a feed has no shapes.txt, a shape is synthesised from the stop sequence.
* Loading writes a temp database and atomically swaps it in, so a running server never
  sees a half-loaded feed.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import math
import os
import sqlite3
import zipfile
from array import array
from collections import OrderedDict
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from .geo import Polyline, haversine_m

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE routes(route_id TEXT PRIMARY KEY, short_name TEXT, long_name TEXT);
CREATE TABLE stops(stop_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL);
CREATE INDEX stops_geo ON stops(lat, lon);
CREATE TABLE shapes(shape_key TEXT PRIMARY KEY, pts BLOB);
CREATE TABLE patterns(pattern_id INTEGER PRIMARY KEY, shape_key TEXT, route_id TEXT, headsign TEXT);
CREATE TABLE pattern_stops(
  pattern_id INTEGER, seq INTEGER, stop_id TEXT, dist_m REAL,
  PRIMARY KEY(pattern_id, seq)
) WITHOUT ROWID;
CREATE INDEX pattern_stops_stop ON pattern_stops(stop_id);
CREATE TABLE trips(trip_id TEXT PRIMARY KEY, pattern_id INTEGER) WITHOUT ROWID;
"""


SCHEMA_VERSION = "2"  # bump when SCHEMA / how it is filled changes: older prebuilt databases are then refused


def _rows(zf: zipfile.ZipFile, name: str):
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    return csv.DictReader(io.TextIOWrapper(zf.open(info), encoding="utf-8-sig", newline=""))


def _columns(zf: zipfile.ZipFile, name: str, *cols: str):
    """Rows of a big table as plain tuples of just the wanted columns (about twice as fast as DictReader)."""
    try:
        info = zf.getinfo(name)
    except KeyError:
        return
    reader = csv.reader(io.TextIOWrapper(zf.open(info), encoding="utf-8-sig", newline=""))
    header = [h.strip() for h in next(reader, [])]
    try:
        idx = [header.index(c) for c in cols]
    except ValueError:
        return
    for row in reader:
        try:
            yield tuple(row[i] for i in idx)
        except IndexError:
            continue


def _batched(it, n=50_000):
    batch = []
    for row in it:
        batch.append(row)
        if len(batch) >= n:
            yield batch
            batch = []
    if batch:
        yield batch


def load_gtfs_zip(zip_path: str | Path, db_path: str | Path) -> dict[str, int]:
    """Parse a GTFS zip and (atomically) write the runtime database. Returns row counts.

    Memory stays flat on city-scale feeds: the two huge tables (stop_times, shapes) are
    streamed into a scratch SQLite file on disk and read back one trip / one shape at a
    time, instead of being held in Python dicts.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".tmp")
    work_path = db_path.with_suffix(".work")
    for f in (tmp, work_path):
        f.unlink(missing_ok=True)
    try:
        return _load(zip_path, db_path, tmp, work_path)
    finally:
        tmp.unlink(missing_ok=True)
        work_path.unlink(missing_ok=True)


def _load(zip_path, db_path: Path, tmp: Path, work_path: Path) -> dict[str, int]:
    work = sqlite3.connect(work_path)
    work.executescript(
        "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
        "CREATE TABLE st(trip_id TEXT, seq INTEGER, stop_id TEXT);"
        "CREATE TABLE sh(shape_id TEXT, seq INTEGER, lat REAL, lon REAL);"
    )
    with zipfile.ZipFile(zip_path) as zf:
        stops: dict[str, tuple[str, float, float]] = {}
        for r in _rows(zf, "stops.txt") or []:
            try:
                stops[r["stop_id"]] = (r.get("stop_name", ""), float(r["stop_lat"]), float(r["stop_lon"]))
            except (KeyError, ValueError):
                continue
        routes = {
            r["route_id"]: (r.get("route_short_name", ""), r.get("route_long_name", ""))
            for r in (_rows(zf, "routes.txt") or [])
        }
        trips: dict[str, tuple[str, str | None, str]] = {}
        for r in _rows(zf, "trips.txt") or []:
            trips[r["trip_id"]] = (r["route_id"], r.get("shape_id") or None, r.get("trip_headsign", ""))

        def shape_rows():
            cols = ("shape_id", "shape_pt_sequence", "shape_pt_lat", "shape_pt_lon")
            for sid, seq, lat, lon in _columns(zf, "shapes.txt", *cols):
                try:
                    yield (sid, int(seq), float(lat), float(lon))
                except ValueError:
                    continue

        def stop_time_rows():
            for trip_id, seq, stop_id in _columns(zf, "stop_times.txt", "trip_id", "stop_sequence", "stop_id"):
                try:
                    yield (trip_id, int(seq), stop_id)
                except ValueError:
                    continue

        for batch in _batched(shape_rows()):
            work.executemany("INSERT INTO sh VALUES (?,?,?,?)", batch)
        for batch in _batched(stop_time_rows()):
            work.executemany("INSERT INTO st VALUES (?,?,?)", batch)
    work.executescript("CREATE INDEX sh_i ON sh(shape_id, seq); CREATE INDEX st_i ON st(trip_id, seq);")

    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO routes VALUES (?,?,?)", [(k, *v) for k, v in routes.items()])
    con.executemany("INSERT INTO stops VALUES (?,?,?,?)", [(k, *v) for k, v in stops.items()])

    line_cache: dict[str, Polyline] = {}
    written: set[str] = set()

    def line_for(shape_key: str, shape_id: str | None, seq_stops: tuple[str, ...]) -> Polyline | None:
        ln = line_cache.get(shape_key)
        if ln is None:
            if shape_id is not None:
                pts = list(work.execute("SELECT lat, lon FROM sh WHERE shape_id=? ORDER BY seq", (shape_id,)))
                ln = Polyline(pts) if len(pts) >= 2 else None
            else:
                ln = Polyline([(stops[x][1], stops[x][2]) for x in seq_stops])
            if ln is None:
                return None
            if len(line_cache) > 64:
                line_cache.clear()
            line_cache[shape_key] = ln
        if shape_key not in written:
            flat = array("d")
            for la, lo in ln.pts:
                flat.extend((la, lo))
            con.execute("INSERT OR IGNORE INTO shapes VALUES (?,?)", (shape_key, flat.tobytes()))
            written.add(shape_key)
        return ln

    patterns: dict[tuple, int] = {}
    n_patterns = n_trips = 0
    # One trip at a time, in (trip_id, stop_sequence) order straight from the index.
    for trip_id, grp in groupby(
        work.execute("SELECT trip_id, stop_id FROM st ORDER BY trip_id, seq"), key=itemgetter(0)
    ):
        meta = trips.get(trip_id)
        if meta is None:
            continue
        route_id, shape_id, headsign = meta
        seq_stops = tuple(sid for _, sid in grp if sid in stops)
        if len(seq_stops) < 2:
            continue
        key = (route_id, shape_id, seq_stops)
        pid = patterns.get(key)
        if pid is None:
            if shape_id:
                shape_key = shape_id
                line = line_for(shape_key, shape_id, seq_stops)
            else:
                line = None
            if line is None:  # no (usable) shape: synthesise one from the stop sequence
                shape_key = "synth:" + hashlib.sha1(",".join(seq_stops).encode()).hexdigest()[:12]
                line = line_for(shape_key, None, seq_stops)
            pid = n_patterns = n_patterns + 1
            patterns[key] = pid
            con.execute("INSERT INTO patterns VALUES (?,?,?,?)", (pid, shape_key, route_id, headsign))
            prev = 0.0
            rows = []
            for i, sid in enumerate(seq_stops):
                _, la, lo = stops[sid]
                d, _off = line.project(la, lo, hint=prev, back_tol=0.0, fwd_window=6000.0)
                prev = max(prev, d)  # stop distances must be non-decreasing along a trip
                rows.append((pid, i, sid, prev))
            con.executemany("INSERT INTO pattern_stops VALUES (?,?,?,?)", rows)
        con.execute("INSERT INTO trips VALUES (?,?)", (trip_id, pid))
        n_trips += 1

    counts = {
        "routes": len(routes),
        "stops": len(stops),
        "shapes": len(written),
        "patterns": n_patterns,
        "trips": n_trips,
    }
    con.execute("INSERT INTO meta VALUES ('counts', ?)", (repr(counts),))
    con.execute("INSERT INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
    con.commit()
    con.close()
    work.close()
    os.replace(tmp, db_path)
    log.info("loaded GTFS: %s", counts)
    return counts


# ------------------------------------------------------------------ prebuilt databases
# Parsing the feed zip is slow on a small host (minutes on a shared free-tier CPU). The same
# SQLite file can be built once (`bustracker build-static`), kept privately and simply downloaded.
SQLITE_MAGIC = b"SQLite format 3\x00"


def sniff_static_file(path: str | Path) -> str:
    """'sqlite-gz', 'sqlite', 'zip' or 'unknown' — what a downloaded static-data file is."""
    with open(path, "rb") as f:
        head = f.read(16)
    if head[:2] == b"\x1f\x8b":
        return "sqlite-gz"
    if head == SQLITE_MAGIC:
        return "sqlite"
    if head[:2] == b"PK":
        return "zip"
    return "unknown"


def install_prebuilt_db(src: str | Path, db_path: str | Path) -> dict:
    """Install a prebuilt (optionally gzipped) runtime database, after checking it matches this code."""
    import gzip
    import shutil

    src, db_path = Path(src), Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    try:
        if sniff_static_file(src) == "sqlite-gz":
            with gzip.open(src, "rb") as fi, open(tmp, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
        else:
            shutil.copyfile(src, tmp)
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            meta = dict(con.execute("SELECT key, value FROM meta"))
        except sqlite3.DatabaseError as exc:
            raise RuntimeError(f"prebuilt static database is unreadable: {exc}") from exc
        finally:
            con.close()
        if meta.get("schema") != SCHEMA_VERSION:
            raise RuntimeError(
                f"prebuilt static database has schema {meta.get('schema')!r}, this version needs {SCHEMA_VERSION!r}: "
                "rebuild it with `bustracker build-static` (or point GTFS_STATIC_URL at the GTFS zip)"
            )
        os.replace(tmp, db_path)
        return eval(meta.get("counts", "{}"), {"__builtins__": {}})  # noqa: S307 – our own literal
    finally:
        tmp.unlink(missing_ok=True)


def export_prebuilt_db(db_path: str | Path, out_gz: str | Path) -> int:
    """Compact + gzip a runtime database for hosting. Returns the output size in bytes."""
    import gzip
    import shutil

    with open(db_path, "rb") as fi, gzip.open(out_gz, "wb", compresslevel=9) as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
    return Path(out_gz).stat().st_size


# ------------------------------------------------------------------ runtime access


@dataclass(slots=True)
class PStop:
    stop_id: str
    name: str
    lat: float
    lon: float
    dist: float


@dataclass(slots=True)
class Pattern:
    pattern_id: int
    route_id: str
    headsign: str
    shape_key: str
    line: Polyline
    stops: list[PStop]


def _norm_route(s: str | None) -> str:
    """Lower-case, no spaces, no leading zeros: how routes are compared when searching."""
    return (s or "").lower().replace(" ", "").lstrip("0")


class StaticData:
    """Read-only view of the static feed with an LRU of decoded patterns."""

    def __init__(self, db_path: str | Path, cache_size: int = 2048):
        self.db_path = Path(db_path)
        self._cache_size = cache_size
        self._patterns: OrderedDict[int, Pattern] = OrderedDict()
        self._trip_cache: dict[str, int | None] = {}
        self._route_index: list | None = None
        self.con = self._open()

    def _open(self) -> sqlite3.Connection:
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False)
        con.row_factory = sqlite3.Row
        return con

    def reload(self) -> None:
        self.con.close()
        self._patterns.clear()
        self._trip_cache.clear()
        self._route_index = None
        self.con = self._open()

    @classmethod
    def available(cls, db_path: str | Path) -> bool:
        return Path(db_path).exists()

    def counts(self) -> dict:
        row = self.con.execute("SELECT value FROM meta WHERE key='counts'").fetchone()
        return eval(row[0], {"__builtins__": {}}) if row else {}  # noqa: S307 – our own literal

    def pattern_id_for_trip(self, trip_id: str) -> int | None:
        if trip_id in self._trip_cache:
            return self._trip_cache[trip_id]
        row = self.con.execute("SELECT pattern_id FROM trips WHERE trip_id=?", (trip_id,)).fetchone()
        pid = row[0] if row else None
        if len(self._trip_cache) > 200_000:
            self._trip_cache.clear()
        self._trip_cache[trip_id] = pid
        return pid

    def pattern(self, pattern_id: int) -> Pattern | None:
        p = self._patterns.get(pattern_id)
        if p is not None:
            self._patterns.move_to_end(pattern_id)
            return p
        row = self.con.execute(
            "SELECT p.route_id, p.headsign, p.shape_key, s.pts FROM patterns p "
            "JOIN shapes s USING(shape_key) WHERE p.pattern_id=?",
            (pattern_id,),
        ).fetchone()
        if row is None:
            return None
        flat = array("d")
        flat.frombytes(row["pts"])
        line = Polyline(list(zip(flat[0::2], flat[1::2], strict=True)))
        stops = [
            PStop(r["stop_id"], r["name"], r["lat"], r["lon"], r["dist_m"])
            for r in self.con.execute(
                "SELECT ps.stop_id, s.name, s.lat, s.lon, ps.dist_m FROM pattern_stops ps "
                "JOIN stops s USING(stop_id) WHERE ps.pattern_id=? ORDER BY ps.seq",
                (pattern_id,),
            )
        ]
        p = Pattern(pattern_id, row["route_id"], row["headsign"], row["shape_key"], line, stops)
        self._patterns[pattern_id] = p
        if len(self._patterns) > self._cache_size:
            self._patterns.popitem(last=False)
        return p

    def pattern_for_trip(self, trip_id: str | None) -> Pattern | None:
        if not trip_id:
            return None
        pid = self.pattern_id_for_trip(trip_id)
        return None if pid is None else self.pattern(pid)

    def stop(self, stop_id: str) -> dict | None:
        r = self.con.execute("SELECT * FROM stops WHERE stop_id=?", (stop_id,)).fetchone()
        return dict(r) if r else None

    def all_stops(self) -> list[list]:
        """Every stop as compact [id, name, lat, lon] rows (for drawing them all on the map)."""
        return [
            [r[0], r[1], round(r[2], 5), round(r[3], 5)]
            for r in self.con.execute("SELECT stop_id, name, lat, lon FROM stops ORDER BY stop_id")
        ]

    def stops_in_bbox(self, w: float, s: float, e: float, n: float, limit: int = 600) -> list[dict]:
        rows = self.con.execute(
            "SELECT * FROM stops WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? LIMIT ?",
            (s, n, w, e, limit),
        )
        return [dict(r) for r in rows]

    def patterns_serving_stop(self, stop_id: str) -> list[tuple[int, int, float]]:
        """[(pattern_id, seq, dist_m)] for every pattern that calls at this stop."""
        rows = self.con.execute("SELECT pattern_id, seq, dist_m FROM pattern_stops WHERE stop_id=?", (stop_id,))
        return [(r[0], r[1], r[2]) for r in rows]

    def routes(self) -> list[dict]:
        return [dict(r) for r in self.con.execute("SELECT * FROM routes ORDER BY short_name")]

    def route(self, route_id: str) -> dict | None:
        r = self.con.execute("SELECT * FROM routes WHERE route_id=?", (route_id,)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------------ search helpers
    def search_stops(self, q: str, limit: int = 8) -> list[dict]:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self.con.execute(
            "SELECT * FROM stops WHERE name LIKE ? ESCAPE '\\' OR stop_id = ? ORDER BY length(name) LIMIT ?",
            (like, q, limit),
        )
        return [dict(r) for r in rows]

    def stops_near(self, lat: float, lon: float, radius_m: float, limit: int = 15) -> list[tuple[dict, float]]:
        """[(stop, straight_line_distance_m)] within radius, nearest first."""
        dlat = radius_m / 111_000.0
        dlon = radius_m / (111_000.0 * max(0.2, math.cos(math.radians(lat))))
        out = []
        for st in self.stops_in_bbox(lon - dlon, lat - dlat, lon + dlon, lat + dlat, limit=2000):
            d = haversine_m(lat, lon, st["lat"], st["lon"])
            if d <= radius_m:
                out.append((st, d))
        out.sort(key=lambda x: x[1])
        return out[:limit]

    def find_route(self, key: str) -> dict | None:
        """Look a route up by id ("R101") or by the number riders know ("101")."""
        r = self.con.execute(
            "SELECT * FROM routes WHERE route_id = ? OR lower(short_name) = lower(?) LIMIT 1", (key, key)
        ).fetchone()
        return dict(r) if r else None

    def search_routes(self, q: str, limit: int = 20) -> list[dict]:
        """Routes whose number matches what a rider typed: "411" finds 411, 411UP, 411DOWN, 411A,
        "0114" finds 0114(NS)UP; matches that merely *contain* the text come last. Leading zeros and
        spaces are ignored. A longer number never matches a shorter query ("41" does not find "411")."""
        key = _norm_route(q)
        if not key:
            return []
        if self._route_index is None:
            self._route_index = [(_norm_route(r["short_name"] or r["route_id"]), r) for r in self.routes()]
        exact, number, prefix, contains = [], [], [], []
        for name, r in self._route_index:
            if name == key:
                exact.append(r)
            elif name.startswith(key):
                (number if not name[len(key)].isdigit() else prefix).append(r)
            elif key in name:
                contains.append(r)
        for lst in (number, prefix, contains):
            lst.sort(key=lambda r: (len(r["short_name"] or ""), r["short_name"] or ""))
        return (exact + number + prefix + contains)[:limit]

    def routes_for_number(self, q: str) -> list[dict]:
        """Every route that is "bus <q>": the exact name and its UP/DOWN/variant siblings."""
        key = _norm_route(q)
        exact = [r for r in self.search_routes(q, 500) if _norm_route(r["short_name"] or r["route_id"]) == key]
        if exact:
            return exact
        out = []
        for r in self.search_routes(q, 500):
            name = _norm_route(r["short_name"])
            if name.startswith(key) and not name[len(key)].isdigit():
                out.append(r)
        return out

    def patterns_for_route(self, route_id: str) -> list[int]:
        rows = self.con.execute("SELECT pattern_id FROM patterns WHERE route_id=? ORDER BY pattern_id", (route_id,))
        return [r[0] for r in rows]
