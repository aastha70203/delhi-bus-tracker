from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class Vehicle:
    id: str
    lat: float
    lon: float
    ts: int  # unix seconds, as reported by the vehicle's AVL unit
    trip_id: str | None = None
    route_id: str | None = None
    bearing: float | None = None
    speed: float | None = None  # m/s
    cell: str = ""  # H3 cell, filled in by the store

    def to_wire(self) -> list:
        """Compact row sent to browsers: [id, lat, lon, bearing, speed_mps, route, ts]."""
        return [
            self.id,
            round(self.lat, 5),
            round(self.lon, 5),
            None if self.bearing is None else round(self.bearing),
            None if self.speed is None else round(self.speed, 1),
            self.route_id,
            self.ts,
        ]

    def to_bus(self) -> list:
        """Lossless row used on the inter-process bus (Redis)."""
        return [self.id, self.lat, self.lon, self.ts, self.trip_id, self.route_id, self.bearing, self.speed]

    @classmethod
    def from_bus(cls, r: list) -> Vehicle:
        return cls(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7])
