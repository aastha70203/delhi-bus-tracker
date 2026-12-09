"""In-memory vehicle store with an H3 cell index."""

from __future__ import annotations

from collections.abc import Iterable

from .geo import cell_of
from .models import Vehicle


class VehicleStore:
    def __init__(self, h3_res: int):
        self.h3_res = h3_res
        self.vehicles: dict[str, Vehicle] = {}
        self.by_cell: dict[str, set[str]] = {}

    def __len__(self) -> int:
        return len(self.vehicles)

    def upsert(self, v: Vehicle) -> str | None:
        """Insert/replace a vehicle; returns its previous cell (None if new)."""
        v.cell = cell_of(v.lat, v.lon, self.h3_res)
        old = self.vehicles.get(v.id)
        old_cell = old.cell if old else None
        if old_cell != v.cell:
            if old_cell is not None:
                members = self.by_cell.get(old_cell)
                if members is not None:
                    members.discard(v.id)
                    if not members:
                        del self.by_cell[old_cell]
            self.by_cell.setdefault(v.cell, set()).add(v.id)
        self.vehicles[v.id] = v
        return old_cell

    def remove(self, vid: str) -> Vehicle | None:
        v = self.vehicles.pop(vid, None)
        if v is not None:
            members = self.by_cell.get(v.cell)
            if members is not None:
                members.discard(vid)
                if not members:
                    del self.by_cell[v.cell]
        return v

    def expire(self, now: float, max_age_s: float) -> list[Vehicle]:
        stale = [vid for vid, v in self.vehicles.items() if now - v.ts > max_age_s]
        return [v for vid in stale if (v := self.remove(vid)) is not None]

    def in_cells(self, cells: Iterable[str], routes: set[str] | None = None) -> list[Vehicle]:
        out: list[Vehicle] = []
        for c in cells:
            for vid in self.by_cell.get(c, ()):
                v = self.vehicles[vid]
                if routes is None or v.route_id in routes:
                    out.append(v)
        return out
