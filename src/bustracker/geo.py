"""Geometry helpers: great-circle math, polyline projection and H3 cell covering."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Sequence

import h3

EARTH_R = 6_371_008.8


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


class Polyline:
    """A route shape with fast "distance along the line" queries.

    Uses a local equirectangular projection fixed at the line's mean latitude, which is
    accurate to well under 0.5% at city scale and makes segment maths trivial.
    """

    def __init__(self, pts: Sequence[tuple[float, float]]):
        if len(pts) < 2:
            raise ValueError("polyline needs >= 2 points")
        self.pts = list(pts)  # (lat, lon)
        lat0 = sum(p[0] for p in pts) / len(pts)
        self._ky = math.radians(1) * EARTH_R
        self._kx = self._ky * math.cos(math.radians(lat0))
        self._xy = [(lon * self._kx, lat * self._ky) for lat, lon in pts]
        cum = [0.0]
        for (x0, y0), (x1, y1) in zip(self._xy, self._xy[1:], strict=False):
            cum.append(cum[-1] + math.hypot(x1 - x0, y1 - y0))
        self.cum = cum
        self.length = cum[-1]
        lats, lons = [p[0] for p in pts], [p[1] for p in pts]
        self._bbox = (min(lats), min(lons), max(lats), max(lons))

    def project(
        self,
        lat: float,
        lon: float,
        hint: float | None = None,
        back_tol: float = 80.0,
        fwd_window: float = 4000.0,
    ) -> tuple[float, float]:
        """Return (distance_along_m, offset_m) of the closest point on the line.

        With `hint` (the previous progress) the search is restricted to a window around it
        so loops/out-and-back shapes don't snap to the wrong leg; if the window yields a
        poor fit (> 150 m) we fall back to a global search.
        """
        x, y = lon * self._kx, lat * self._ky
        n = len(self._xy) - 1
        if hint is not None:
            lo = max(0, bisect_right(self.cum, hint - back_tol) - 1)
            hi = min(n, bisect_right(self.cum, hint + fwd_window))
            best = self._scan(x, y, lo, hi)
            if best[1] <= 150.0:
                return best
        return self._scan(x, y, 0, n)

    def _scan(self, x: float, y: float, lo: int, hi: int) -> tuple[float, float]:
        best_d, best_off = 0.0, float("inf")
        xy, cum = self._xy, self.cum
        for i in range(lo, hi):
            x0, y0 = xy[i]
            dx, dy = xy[i + 1][0] - x0, xy[i + 1][1] - y0
            seg2 = dx * dx + dy * dy
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / seg2))
            off = math.hypot(x - (x0 + t * dx), y - (y0 + t * dy))
            if off < best_off:
                best_off = off
                best_d = cum[i] + t * math.sqrt(seg2)
        return best_d, best_off

    def point_at(self, dist: float) -> tuple[float, float]:
        dist = max(0.0, min(self.length, dist))
        i = min(bisect_right(self.cum, dist) - 1, len(self.pts) - 2)
        seg = self.cum[i + 1] - self.cum[i]
        t = 0.0 if seg == 0 else (dist - self.cum[i]) / seg
        (la0, lo0), (la1, lo1) = self.pts[i], self.pts[i + 1]
        return la0 + t * (la1 - la0), lo0 + t * (lo1 - lo0)

    def near(self, lat: float, lon: float, margin_m: float) -> bool:
        """Cheap test: is the point within `margin_m` of the line's bounding box?"""
        s, w, n, e = self._bbox
        dlat = margin_m / 111_000.0
        dlon = margin_m / self._kx  # _kx = metres per degree of longitude
        return s - dlat <= lat <= n + dlat and w - dlon <= lon <= e + dlon

    def slice(self, d0: float, d1: float) -> list[tuple[float, float]]:
        """Points of the sub-line between two distances along the line."""
        d0, d1 = max(0.0, min(d0, d1)), min(self.length, max(d0, d1))
        mid = [pt for pt, c in zip(self.pts, self.cum, strict=True) if d0 < c < d1]
        return [self.point_at(d0), *mid, self.point_at(d1)]

    def heading_at(self, dist: float) -> float:
        a = self.point_at(dist - 15)
        b = self.point_at(dist + 15)
        return bearing_deg(a[0], a[1], b[0], b[1])


# ---------------------------------------------------------------- H3


def cell_of(lat: float, lon: float, res: int) -> str:
    return h3.latlng_to_cell(lat, lon, res)


def cells_for_bbox(west: float, south: float, east: float, north: float, res: int, max_cells: int) -> set[str]:
    """H3 cells covering a viewport (padded by one cell edge so partial cells are included).

    If the viewport is so large it would exceed `max_cells`, it is shrunk around its
    centre until it fits – the server never does unbounded work for one client.
    """
    south, north = max(-85.0, min(south, north)), min(85.0, max(south, north))
    if west > east:
        west, east = east, west
    area_km2 = h3.average_hexagon_area(res, unit="km^2")
    edge_deg = h3.average_hexagon_edge_length(res, unit="km") / 111.0
    cx, cy = (west + east) / 2, (south + north) / 2
    hw, hh = (east - west) / 2 + edge_deg, (north - south) / 2 + edge_deg
    for _ in range(40):
        est = (2 * hw * 111.0 * math.cos(math.radians(cy))) * (2 * hh * 111.0) / area_km2
        if est <= max_cells * 0.8:
            break
        hw, hh = hw * 0.85, hh * 0.85
    poly = h3.LatLngPoly([(cy - hh, cx - hw), (cy - hh, cx + hw), (cy + hh, cx + hw), (cy + hh, cx - hw)])
    cells = set(h3.h3shape_to_cells(poly, res))
    cells.add(h3.latlng_to_cell(cy, cx, res))  # never return an empty cover
    return cells
