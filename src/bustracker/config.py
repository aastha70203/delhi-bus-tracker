"""Runtime configuration, read from environment variables (12-factor)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_VP_URL = (
    "https://dts-backend.transportstack.in/api/dataset/otd/get-file"
    "?agency=delhi-buses&category=realtime_gtfs&filename=VehiclePositions.pb"
)


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None else v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # "live" polls the Delhi OTD GTFS-realtime feed; "sim" runs a built-in fleet simulator.
    mode: str = "sim"
    otd_api_key: str | None = None
    vehicle_positions_url: str = DEFAULT_VP_URL
    gtfs_static_url: str | None = None
    gtfs_static_token: str | None = None  # bearer token for a private download (e.g. GitHub release asset)
    gtfs_static_path: Path | None = None
    # Android app (Trusted Web Activity) verification: package name + signing-key SHA-256 fingerprint(s)
    android_package: str | None = None
    android_sha256: tuple[str, ...] = ()
    poll_interval_s: float = 10.0
    # Added to every vehicle timestamp. Some AVL feeds report local time as if it were UTC
    # (a +19800 s skew): /api/stats shows `feed_clock_skew_s` so you can spot and correct that.
    feed_ts_offset_s: int = 0
    data_dir: Path = Path("./data")

    # Geospatial index: H3 resolution 7 ~ 1.2 km edge, ~5 km2 per cell.
    h3_res: int = 7
    max_cells_per_client: int = 1500
    # (west, south, east, north) – readings outside are dropped as GPS garbage.
    geo_bbox: tuple[float, float, float, float] = (76.6, 28.0, 77.9, 29.2)
    stale_after_s: int = 180

    # Fan-out
    max_clients: int = 5000
    client_queue_size: int = 16
    send_timeout_s: float = 5.0

    # Horizontal scaling: when set, the feed poller publishes to Redis and every replica
    # consumes the same stream. Exactly one replica should run with INGEST_ENABLED=true.
    redis_url: str | None = None
    ingest_enabled: bool = True

    # Simulator
    sim_routes: int = 24
    sim_vehicles: int = 360
    sim_warmup_hours: int = 24
    sim_seed: int = 7

    cors_origins: tuple[str, ...] = field(default_factory=tuple)
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> Settings:
        e = os.getenv
        bbox = tuple(float(x) for x in e("GEO_BBOX", "76.6,28.0,77.9,29.2").split(","))
        static_path = e("GTFS_STATIC_PATH")
        mode = e("MODE", "live" if e("OTD_API_KEY") else "sim").lower()
        if mode not in {"live", "sim"}:
            raise ValueError(f"MODE must be 'live' or 'sim', got {mode!r}")
        return cls(
            mode=mode,
            otd_api_key=e("OTD_API_KEY") or None,
            vehicle_positions_url=e("VEHICLE_POSITIONS_URL", DEFAULT_VP_URL),
            gtfs_static_url=e("GTFS_STATIC_URL") or None,
            gtfs_static_token=e("GTFS_STATIC_TOKEN") or None,
            gtfs_static_path=Path(static_path) if static_path else None,
            android_package=e("ANDROID_PACKAGE") or None,
            android_sha256=tuple(x.strip().upper() for x in e("ANDROID_SHA256", "").split(",") if x.strip()),
            poll_interval_s=float(e("POLL_INTERVAL_S", "10")),
            feed_ts_offset_s=int(e("FEED_TS_OFFSET_S", "0")),
            data_dir=Path(e("DATA_DIR", "./data")),
            h3_res=int(e("H3_RES", "7")),
            max_cells_per_client=int(e("MAX_CELLS_PER_CLIENT", "1500")),
            geo_bbox=bbox,  # type: ignore[arg-type]
            stale_after_s=int(e("STALE_AFTER_S", "180")),
            max_clients=int(e("MAX_CLIENTS", "5000")),
            client_queue_size=int(e("CLIENT_QUEUE_SIZE", "16")),
            send_timeout_s=float(e("SEND_TIMEOUT_S", "5")),
            redis_url=e("REDIS_URL") or None,
            ingest_enabled=_bool("INGEST_ENABLED", True),
            sim_routes=int(e("SIM_ROUTES", "24")),
            sim_vehicles=int(e("SIM_VEHICLES", "360")),
            sim_warmup_hours=int(e("SIM_WARMUP_HOURS", "24")),
            sim_seed=int(e("SIM_SEED", "7")),
            cors_origins=tuple(x for x in e("CORS_ORIGINS", "").split(",") if x),
            log_level=e("LOG_LEVEL", "INFO").upper(),
        )

    @property
    def static_db(self) -> Path:
        return self.data_dir / "static.sqlite"

    @property
    def speeds_db(self) -> Path:
        return self.data_dir / "speeds.sqlite"
