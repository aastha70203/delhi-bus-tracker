---
title: Delhi Live Bus Tracker
emoji: 🚌
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
---

# Delhi Live Bus Tracker

**Live demo: <https://delhi-bus-tracker.onrender.com>** &nbsp;(free hosting: the first visit after a quiet spell can take
about a minute to wake up, and a few more minutes to load the route data)

Real-time bus positions for Delhi on a live map, a trip planner (with one-change journeys and approximate fares), and
predicted arrival times at every stop.

![Live buses coloured by speed, with every bus stop (dark theme)](docs/screenshot-map.png)

*Live view: ~3,000 real buses from the Delhi Transport Stack feed, coloured by speed (red slow, amber, green moving),
with every bus stop as a small dot. Screenshots use a flat background instead of street-map tiles; the live site shows
OpenStreetMap.*

![Trip planner: a one-change journey with arrival window and total fare](docs/screenshot-planner.png)

*Trip planner: pick two bus stops. With no direct bus, it finds a journey with one change, shows the arrival time and
likely window, the steps for each bus, and the total fare in the corner.*

<img src="docs/screenshot-phone.png" alt="The planner on a phone" width="300">

*The same app on a phone: a bottom sheet with the results, and the fare just above it.*

It ingests the [Delhi Open Transit Data](https://otd.delhi.gov.in/) **GTFS-realtime** feed, indexes vehicles
with **H3**, fans position updates out to browsers over **WebSockets** (each client only receives what is in
its viewport), and predicts ETAs from **historical segment speeds** plus a live congestion signal.

No API key? It runs out of the box on a built-in **simulator** that produces the same artefacts as a real
agency (a GTFS zip + a stream of positions), so every component is exercised end to end.

```
                      ┌────────────────────────── one process, or split across replicas ─────────────────────────┐
 OTD GTFS-rt  ─poll─► │ Bus ──► Pipeline ──► VehicleStore ──► Hub ──► WebSocket clients (MapLibre UI)             │
 (or simulator)       │ local/   validate      H3 cell index   cell → subscribers                                  │
                      │ Redis    dedupe        by_cell         serialize once, bounded queues                      │
                      │          map-match ─► SpeedModel ─► ETA   (REST: /api/stops/{id}/arrivals, /api/vehicles/…)│
                      └─────────────────────────────────────────────────────────────────────────────────────────┘
 Static GTFS ─load once─► SQLite (patterns, stop distances along shape)        /metrics ─► Prometheus
```

## Features for riders
* **Trip planner** – enter a start and destination (type a stop name, use *my location* for the nearest stops, or pick a stop on
  the map) and choose **Leave now** or **Leave at** a time in the next 48 h. You get door-to-door options:
  walk → wait → ride → walk, with arrival time and a likely window. *Leave now* uses the buses actually approaching the
  stop (and only the ones you can reach after walking there); a future time uses the historical pace for that hour and a
  headway-based wait, and is labelled as an estimate. Optionally restrict to one **bus number**.
  Each result shows the arrival time and likely window and an **approximate fare** (published DTC distance slabs, non-AC
  and AC; the feed itself has no fares). **No direct bus?** It searches journeys with **one change** (bus A, then bus B
  from the same or a nearby stop) and times the second bus from when the first arrives. The **total fare** for the
  selected trip is shown in the bottom-right corner.
* **Find a bus** – type a bus number (partial is fine: `411` finds 411UP, 411DOWN…) to see the route on the map and
  every live bus on it; **Which bus am I on?** finds the bus nearest your GPS position.
* **Live trip tracking** – tap *Track this bus* (from the planner, the finder, or any bus on the map: *I'm on this bus*).
  Choose where you're getting off and the tracker shows a countdown, stops remaining and progress, follows the bus on the
  map, and keeps you informed: a **progress update every 30 s / 1 / 2 / 5 min** (or off) plus alerts at *3 stops to go*,
  *your stop is next*, *get off now*, *you may have passed it*, and *lost contact with the bus*. Alerts appear in-app and,
  if you allow them, as **browser notifications**, optional **voice**, and vibration. Tracking resumes after a reload.
  The screen is kept awake while tracking where the browser supports it. Tap any bus on the map for its route,
  its next stops and when it reaches your From and To stops.

> **Background limits (honest):** updates are produced by the open page. Phones may throttle or suspend a page that is in
> the background or locked; the wake-lock helps, but true background push (service worker + a push server) is not built
> yet — see Roadmap. Geolocation needs HTTPS (fine on a deployed site, and on `localhost`).

* **Phone friendly** – bottom-sheet planner with a drag handle, notch/safe-area support, big touch targets, and an
  *Add to Home Screen* icon on iPhone and Android. Light and dark themes follow your device.

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
bustracker serve            # http://localhost:8000  (simulator mode, no key needed)
```

or with Docker: `docker compose up --build`.

First start in sim mode takes ~10 s: it builds a synthetic network and pre-trains the ETA model on 24 h of
simulated traffic (cached in `./data` afterwards).

### Going live with real Delhi data
Live mode needs two things from the [Delhi Transport Stack](https://delhi.transportstack.in/) (the former OTD portal): an
**API key** and the **static GTFS** zip (stops/routes/shapes/trips) that goes with the real-time feed.

1. Register at <https://delhi.transportstack.in/>, open *Data & Services* → **Delhi Buses: GTFS-RT feed** and subscribe.
   On approval the **API key is emailed to you** (sent as the `x-api-key` header).
2. Open **Delhi Buses: GTFS Static Data**, request it and click *Download Now*. The file needs your login, so host the zip
   somewhere private. The data licence forbids public redistribution, so don't commit it or publish it in a public repo.
   Recommended: attach the zip to a release of a **private** GitHub repo and set
   `GTFS_STATIC_URL=github:<owner>/<repo>@<tag>/<file>.zip` plus `GTFS_STATIC_TOKEN=<fine-grained token, Contents: read-only>`.
   Or commit the zip to a private repo and use `GTFS_STATIC_URL=github-file:<owner>/<repo>@main/data/<file>.zip`
   (same token). Alternatively mount it and set `GTFS_STATIC_PATH`.

   **Fast start (recommended on small hosts).** Parsing the zip takes minutes on a shared free-tier CPU. Build the
   ready-to-use database once and host *that* privately instead (10 MB, installs in well under a second):

   ```bash
   bustracker build-static delhi_buses_static_gtfs_v1.zip static.sqlite.gz
   ```

   Then point `GTFS_STATIC_URL` at the `.sqlite.gz` (same `github-file:` link and token as above). The server detects
   whether it was given a zip or a prebuilt database. A prebuilt file made by an older version is refused with a clear
   message; rebuild it after upgrading.
3. Set environment variables (`.env` locally, or *Environment* in Render):
   `OTD_API_KEY=<your key>`, `GTFS_STATIC_URL=<that link>`. Leave `MODE` unset (it becomes `live` when a key is present)
   and remove any old `MODE=sim`.
4. Start it. The server answers immediately; the static feed downloads and loads **in the background** (the banner says
   *Loading Delhi route data…*); live positions appear as soon as the first batch arrives.
5. Open `/api/stats` and check the `feed` block:
   * `last_batch.received` > 0 and `trip_matched` (or `route_matched`) > 0 → buses are being matched to routes.
   * `clock_skew_s` near 0 → good. A steady ≈19800 means the feed labels local time as UTC → set `FEED_TS_OFFSET_S=-19800`.
   * `static_status` `ready`; `static_error` / `feed.last_error` explain failures (bad key → *HTTP 401/403*, a login page
     instead of a zip, etc.).

Built for real-world feeds: the loader streams the big GTFS tables through SQLite (≈80 MB peak for the 1.9 M stop-times of the real Delhi feed, so it
fits Render's free 512 MB); buses without a `trip_id` are matched to their route's shape by position and heading;
millisecond timestamps are normalised; `/readyz` reports *degraded* rather than failing if the portal is down at boot.

> **Verified on real data.** The live demo runs on the real Delhi feed: ~3,000–4,000 buses per poll, 6,862 stops,
> 2,574 routes. A replay of real positions showed 80 % of buses within 120 m of their route's shape (median 9 m).
> The static data's licence forbids public redistribution, which is why it lives in a private repo (see above).
> Review the portal's terms of use for attribution and rate limits; the map credits "Bus data: Delhi Transport Stack
> (DTC / DoT)".

**Fares.** The feed contains no fares, so the app shows an *approximate* range from the published DTC distance slabs
(non-AC ₹5/10/15 at 4/10 km; AC ₹10/15/20/25 at 4/8/12 km). It shows both because the data doesn't say which buses
are AC. Treat it as a guide, not the price you will be charged.

## Deploy

| Target | How |
|---|---|
| Any Docker host | `docker compose up -d --build` |
| Render (free plan) | New → Blueprint → this repo (`render.yaml`); sleeps when idle |
| Fly.io | `fly launch --copy-config --no-deploy && fly volumes create bt_data --size 1 && fly deploy` |
| Hugging Face Spaces (free) | see [Deploy on Hugging Face](#deploy-on-hugging-face-spaces) |
| Scaled | `docker compose --profile scale up --build --scale web=3` (nginx → N web replicas ← Redis ← 1 poller) |

### Deploy on Hugging Face Spaces
1. Create a **Docker** Space (huggingface.co/new-space → SDK: Docker → Blank, hardware: CPU basic, free).
2. Create a Hugging Face access token with **Write** permission (Settings → Access Tokens).
3. In this GitHub repo: Settings → Secrets and variables → Actions → add secret `HF_TOKEN` and variable `HF_SPACE` (`your-hf-username/your-space-name`).
4. Actions → **deploy-hf-space** → Run workflow. It force-pushes `main` to the Space, which builds and starts.
The front-matter block at the top of this README is what Spaces reads (`sdk: docker`, `app_port: 7860`).
Free Spaces sleep when idle and the ETA model is re-trained on wake (simulator mode).

The container runs as a non-root user, has a `HEALTHCHECK`, honours `$PORT`, serves liveness at `/healthz`,
readiness at `/readyz` (503 until the first batch is processed) and Prometheus metrics at `/metrics`.
All front-end assets (including MapLibre) are vendored – no third-party CDN at runtime other than map tiles (OpenStreetMap).

> The Dockerfile/compose/Render/Fly files are written but the image **was not built in the authoring sandbox**
> (no Docker daemon). What was verified: a clean wheel build + install runs `bustracker serve` and serves all
> assets; the Redis topology (separate poller and web processes through a real `redis-server`) works.
> CI (`.github/workflows/ci.yml`) builds the image and smoke-tests it on every push.

## How it works

### Ingestion & stream processing (`feed.py`, `pipeline.py`, `bus.py`)
* Polls `VehiclePositions.pb` every 10 s with exponential backoff + jitter; garbage/5xx payloads are counted and
  survived (tested).
* Per position: bounds check → drop replays (`ts <= last ts`, common in AVL feeds) → derive bearing if absent →
  upsert → **map-match** onto the trip's shape and update progress.
* The `Bus` abstraction is in-process by default. With `REDIS_URL`, one replica polls and **every** replica
  consumes the same Redis stream and builds identical state – so web replicas scale horizontally and no replica
  needs a shared database.

### Geospatial indexing (`geo.py`, `state.py`)
* Vehicles are indexed by **H3 res-7** cell (~1.2 km edge). A viewport is converted to a covering cell set
  (padded one cell, hard-capped so one client can't cause unbounded work).
* Routes are matched with a windowed polyline projection (previous progress as hint), so loops and
  out-and-back shapes don't snap to the wrong leg; off-route (>400 m) vehicles stay on the map but aren't
  ETA-tracked.

### WebSocket fan-out (`hub.py`)
* Inverted index **cell → subscribed clients**: routing a vehicle costs O(subscribers of its cell), not O(all clients).
* Each vehicle row is JSON-encoded **once** per batch; a client frame is a byte-join of the rows it needs.
* Bounded per-client queues. A slow consumer has its backlog dropped and gets a fresh viewport **snapshot** (deltas
  are superseded by newer state anyway); a client blocked past `SEND_TIMEOUT_S` is disconnected.
* Vehicles leaving a viewport are explicitly removed client-side; subscription changes are token-bucket
  rate-limited; messages are size-capped and malformed input is ignored.

### ETA model (`eta.py`)
* Route shapes are cut into 400 m bins. From consecutive pings of each bus the model learns **pace** (s/m) per
  bin and **hour-of-week bucket** (weekday/weekend × hour, IST). *Pace*, not speed, because travel time is additive
  in pace; and a **ratio of sums** (Σtime/Σdistance) so a 40 s stop that covers 0 m is not lost.
* Estimates are **hierarchically shrunk**: bin|hour → shape|hour → city|hour → city → prior, so a never-seen
  bin degrades gracefully instead of guessing.
* **Live layer:** a decaying per-bin pool of *observed vs. expected* time lets buses behind an incident warn buses
  approaching it (a per-bus correction can't – a bus only feels congestion once inside it). The ratio is
  shrunk towards 1 when evidence is thin, and fades with age.
* Output: ETA plus an ~80 % interval. Dwell time is not modelled separately – it is already inside observed pace.
* **Self-measured accuracy:** the pipeline records its own next-stop predictions and scores them when the bus
  actually arrives → `bt_eta_abs_error_seconds` histogram and `/api/stats` (`eta_accuracy`).

## Measured results

**ETA backtest** (`bustracker backtest`; prequential, 120 simulated buses/24 routes, trained on one weekday,
evaluated 08:00–11:00 next weekday; MAE in seconds for predictions 1–10 min ahead):

| horizon | constant-speed baseline | history | history + live |
|---|---:|---:|---:|
| 1–2 min | 40.2 | 33.1 | 33.0 |
| 2–5 min | 52.4 | 31.3 | 32.4 |
| 5–10 min | 71.5 | 41.7 | 41.7 |
| **overall** | **68.0** | **40.0** | **39.9** |

Honest reading: historical pace cuts error by ~41 % vs. the baseline. The live layer is **roughly neutral on this
simulator** (random incidents are rare there); its mechanism is covered by a unit test rather than claimed as a
measured gain. The absolute numbers are for *simulated* traffic and say nothing about real Delhi accuracy – that
needs recorded real feed data (see Roadmap). With sparse data (2–3 buses per pattern, one training day) the model
does **not** beat the baseline; the tests use a realistic density for that reason. Hyper-parameters (shrinkage K,
live shrink) were chosen with this harness.

**Fan-out load test** (`scripts/loadtest.py`): 1,000 concurrent WebSocket clients with random viewports, 1,453
buses updating **every second** (10× the real feed rate): 0 errors, 0 resyncs, ~1,100 msgs/s, ~35 KB/s per client,
server at ~0.8 core / 257 MB RSS, routing+serialization ≈ 55 ms per batch. Server and load generator shared one
small machine, so this is conservative for the server but not a substitute for testing your own hardware.

## API

| | |
|---|---|
| `GET /api/vehicles?bbox=w,s,e,n&route=ID` | snapshot; rows `[id, lat, lon, bearing, speed_mps, route, ts]` |
| `GET /api/vehicles/{id}` | route, headsign, trip progress, next stops with ETA ± range, shape |
| `GET /api/stops?bbox=w,s,e,n` | stops in a viewport |
| `GET /api/stops/{id}/arrivals` | approaching buses sorted by ETA |
| `GET /api/plan?from=lat,lon&to=lat,lon&depart=now\|<unix>&route=101` | door-to-door options (direct buses; one-change journeys when there is no direct bus): walk/wait/ride/walk, arrival time, approximate fare, shape (`legs` for one-change journeys) |
| `GET /api/track/{vehicle_id}?dest=STOP_ID` | rider's view of one bus: next stop, destination ETA/stops away/status, progress |
| `GET /api/routes/{id or number}` | a route: shape, stops, live buses |
| `GET /api/routes/search?q=411` | routes matching a partial bus number, with how many buses are live on each |
| `GET /api/stops/search?q=` | stop-name search |
| `GET /api/stops/all` | every stop as compact `[id, name, lat, lon]` rows (cached) |
| `GET /api/routes`, `/api/stats` | routes; feed age, model size, live ETA accuracy, static-data status |
| `WS /ws` | `{"op":"sub","bbox":[w,s,e,n],"routes":["R101"]}` → `{"t":"s",…}` snapshot, then `{"t":"d","v":[rows],"r":[removed ids]}` deltas; `{"op":"ping"}` → `{"t":"pong"}` |

## Configuration
All via environment variables – see [`.env.example`](.env.example) (mode, OTD key/URLs, poll interval, H3 resolution,
Redis, limits, CORS, geo bounding box).

## Development
```bash
make test        # 87 tests: geometry, GTFS-rt parsing, loader, ETA maths, pipeline, planner/tracker, hub, API+WebSocket, Redis bus
make lint
make backtest    # ETA vs baseline
make loadtest    # needs a running server
node scripts/e2e_ui.js   # headless-browser test of planner + tracker (needs `playwright`; tiles/geocoder stubbed)
```
Layout: `src/bustracker/{feed,bus,pipeline,state,geo,hub,eta,planner,gtfs_static,simulator,app,cli}.py`,
UI in `src/bustracker/static/` (MapLibre, vanilla JS, no build step).

## Known limitations / roadmap
* **Planner handles at most one change of bus** (shown only when no direct bus exists) and walking is straight-line × a detour factor, not a pedestrian router.
  From/To accept **bus stops only** (search by name, stops near the map centre, stops nearest to you, or a map click that
  snaps to the nearest stop), so every trip starts and ends at a real stop. Arbitrary addresses are not supported.
* **Background alerts:** real push notifications when the page is closed need a service worker + push server. The site
  has an *Add to Home Screen* icon; a store-ready app (offline shell, native alerts) is not built yet.
* **Fares are estimates** (see above) until the portal publishes a fare table.
* On Render's free plan the ETA model's learning is lost on restart (no persistent disk) and the app sleeps when idle.
* Future-time "wait" is an estimate from headway, since there are no live buses for the future; with a real feed, blend in
  the static `stop_times.txt` schedule.
* **No real-data accuracy figure yet.** Next step: record a week of the live feed and replay it through the
  backtest harness; re-tune K and the live constants on real traffic.
* ETA segments are keyed per route-shape. Keying bins by **H3 cell + heading** would let different routes sharing a
  road share congestion evidence (the biggest modelling upgrade).
* History lives in SQLite per replica; for multi-region or long retention use Postgres/Timescale.
* The static feed is loaded into memory during import; very large feeds may need a streaming/sorted approach.
* No REST authentication/rate limiting – put it behind a gateway (nginx/Cloudflare) for public deployment.
* Simulated routes are smooth curves between landmarks, not road-snapped. Basemap tiles come from OpenStreetMap's public
  tile server (no key, but a usage policy applies); swap in your own tile provider for production traffic.
* Consume the GTFS-rt **TripUpdates** feed (when available) to blend agency predictions with the model.
