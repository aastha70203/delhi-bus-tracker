"""Prometheus metrics (served at /metrics)."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry()

VEHICLES = Gauge("bt_vehicles_tracked", "Vehicles currently in the live store", registry=REGISTRY)
FEED_AGE = Gauge("bt_feed_age_seconds", "Seconds since the last successful feed batch", registry=REGISTRY)
BATCHES = Counter("bt_ingest_batches_total", "Feed batches processed", registry=REGISTRY)
UPDATES = Counter("bt_ingest_vehicle_updates_total", "Vehicle position updates applied", registry=REGISTRY)
DROPPED = Counter("bt_ingest_dropped_total", "Positions dropped", ["reason"], registry=REGISTRY)
FEED_ERRORS = Counter("bt_feed_errors_total", "Feed fetch/parse errors", registry=REGISTRY)
PIPELINE_SECONDS = Histogram(
    "bt_pipeline_seconds",
    "Time to process one batch",
    registry=REGISTRY,
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
)
WS_CLIENTS = Gauge("bt_ws_clients", "Connected WebSocket clients", registry=REGISTRY)
WS_SENT = Counter("bt_ws_messages_sent_total", "WebSocket messages sent", registry=REGISTRY)
WS_RESYNCS = Counter("bt_ws_resyncs_total", "Slow-client queue overflows resolved by snapshot", registry=REGISTRY)
WS_DISCONNECTS = Counter("bt_ws_forced_disconnects_total", "Clients dropped for being too slow", registry=REGISTRY)
FANOUT_SECONDS = Histogram(
    "bt_fanout_seconds",
    "Time to route one batch to all clients",
    registry=REGISTRY,
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1),
)
ETA_ABS_ERROR = Histogram(
    "bt_eta_abs_error_seconds",
    "|predicted - actual| arrival time at the next stop",
    registry=REGISTRY,
    buckets=(10, 20, 30, 45, 60, 90, 120, 180, 300, 600),
)
SPEED_OBS = Gauge("bt_speed_model_observations", "Observations absorbed by the ETA model", registry=REGISTRY)
