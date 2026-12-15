"""FastAPI application: REST + WebSocket + health/metrics, and the background workers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import httpx
import orjson
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import __version__
from . import metrics as M
from .bus import make_bus
from .config import Settings
from .eta import SpeedModel
from .feed import FeedClient, poll_loop
from .gtfs_static import StaticData, install_prebuilt_db, load_gtfs_zip, sniff_static_file
from .hub import Hub
from .pipeline import Pipeline
from .planner import MAX_HORIZON_S, plan
from .simulator import FleetSim, build_network, sim_loop, write_gtfs_zip
from .state import VehicleStore

log = logging.getLogger("bustracker")
STATIC_DIR = Path(__file__).parent / "static"
WARMUP_MIN_OBS = 50_000


async def diagnose_github(client: httpx.AsyncClient, url: str, token: str, status: int) -> str:
    """Explain a GitHub refusal without logging the token: bad token, token can't see the repo, or file missing."""
    hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    kind = "fine-grained (github_pat_)" if token.startswith("github_pat_") else "classic/other"
    if token != token.strip() or any(c.isspace() for c in token):
        return "GTFS_STATIC_TOKEN contains whitespace/newline: re-paste it without spaces"
    try:
        parts = url.split("/")
        repo = f"{parts[4]}/{parts[5]}"
        who = await client.get("https://api.github.com/rate_limit", headers=hdr)
        rr = await client.get(f"https://api.github.com/repos/{repo}", headers=hdr)
    except Exception as e:  # network trouble while diagnosing
        return f"GitHub returned {status} and the diagnosis failed ({type(e).__name__})"
    if who.status_code == 401:
        return f"GitHub rejects the token (HTTP 401, {kind}, len={len(token)}): it is invalid, expired or mis-pasted"
    if rr.status_code == 404:
        return (
            f"token ({kind}) is valid but cannot see {repo}: in GitHub token settings set Repository access to "
            f"include this repo and Contents: Read-only"
        )
    if rr.status_code == 200:
        return f"token can see {repo} but GitHub returned {status} for the file: check branch and path in the URL"
    return f"GitHub returned {status}; repo check returned {rr.status_code} ({kind} token)"


def github_file_url(spec: str) -> str:
    """`github-file:owner/repo@ref/path/to/file.zip` -> contents-API URL (private repos, files up to 100 MB)."""
    try:
        repo, rest = spec[len("github-file:") :].split("@", 1)
        ref, path = rest.split("/", 1)
        if repo.count("/") != 1 or not ref or not path:
            raise ValueError
    except ValueError:
        raise RuntimeError("GTFS_STATIC_URL must look like github-file:owner/repo@branch/path/file.zip") from None
    return f"https://api.github.com/repos/{repo}/contents/{path}?ref={ref}"


async def resolve_github_asset(client: httpx.AsyncClient, spec: str, headers: dict[str, str]) -> str:
    """`github:owner/repo@tag/file.zip` -> API URL of that release asset (works for private repos)."""
    try:
        repo, rest = spec[len("github:") :].split("@", 1)
        tag, name = rest.split("/", 1)
    except ValueError:
        raise RuntimeError("GTFS_STATIC_URL must look like github:owner/repo@tag/file.zip") from None
    r = await client.get(
        f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
        headers={**headers, "Accept": "application/vnd.github+json"},
    )
    if r.status_code in (401, 403, 404):
        raise RuntimeError(f"GitHub refused release lookup (HTTP {r.status_code}): check repo, tag, token")
    r.raise_for_status()
    for a in r.json().get("assets", []):
        if a.get("name") == name:
            return a["url"]
    raise RuntimeError(f"release {tag} has no asset named {name}")


class Runtime:
    """Holds every long-lived component; created in the lifespan, shared via app.state."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = VehicleStore(settings.h3_res)
        self.static: StaticData | None = None
        self.model: SpeedModel | None = None
        self.pipeline: Pipeline | None = None
        self.hub: Hub | None = None
        self.bus = make_bus(settings.redis_url)
        self.feed_state: dict = {}
        self.tasks: list[asyncio.Task] = []
        self.ready = False
        self.started_at = time.time()
        self.warmup_done = False
        self.static_status = "loading"  # loading | ready | missing | error
        self.static_error: str | None = None

    # ------------------------------------------------------------ static data
    async def _download_static(self) -> Path:
        s = self.settings
        dest = s.data_dir / "gtfs_download.bin"
        url = s.gtfs_static_url
        params = {"key": s.otd_api_key} if s.otd_api_key and "otd.delhi.gov.in" in url and "key=" not in url else {}  # type: ignore[operator]
        headers: dict[str, str] = {}
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=300), follow_redirects=True) as client:
            if s.gtfs_static_token:
                # Private download. httpx drops Authorization on cross-host redirects, so the token
                # is not forwarded to the storage host GitHub redirects to.
                headers["Authorization"] = f"Bearer {s.gtfs_static_token}"
                if url.startswith("github-file:"):
                    url = github_file_url(url)  # file in a private repo, via the contents API
                    headers["Accept"] = "application/vnd.github.raw+json"
                else:
                    if url.startswith("github:"):
                        url = await resolve_github_asset(client, url, headers)
                    headers["Accept"] = "application/octet-stream"
            log.info("downloading static GTFS from %s", url.split("?")[0])  # type: ignore[union-attr]
            async with client.stream("GET", url, params=params or None, headers=headers) as r:  # type: ignore[arg-type]
                if (
                    r.status_code in (401, 403, 404)
                    and s.gtfs_static_token
                    and url.startswith("https://api.github.com/")
                ):
                    raise RuntimeError(await diagnose_github(client, url, s.gtfs_static_token, r.status_code))
                if r.status_code in (401, 403):
                    raise RuntimeError(f"static GTFS download refused (HTTP {r.status_code}): check OTD_API_KEY / URL")
                r.raise_for_status()
                with open(dest, "wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
        if sniff_static_file(dest) == "unknown":
            raise RuntimeError("GTFS_STATIC_URL returned neither a GTFS zip nor a prebuilt database (wrong link?)")
        log.info("static data downloaded: %.1f MB", dest.stat().st_size / 1e6)
        return dest

    async def prepare_static(self) -> None:
        s = self.settings
        s.data_dir.mkdir(parents=True, exist_ok=True)
        if s.mode == "sim":
            self.net = build_network(s.sim_routes, s.sim_seed)
            zpath = s.data_dir / "sim_gtfs.zip"
            await asyncio.to_thread(write_gtfs_zip, self.net, zpath)
            await asyncio.to_thread(load_gtfs_zip, zpath, s.static_db)
        elif not s.static_db.exists():
            if s.gtfs_static_path:
                await asyncio.to_thread(load_gtfs_zip, s.gtfs_static_path, s.static_db)
            elif s.gtfs_static_url:
                zpath = await self._download_static()
                t0 = time.time()
                if sniff_static_file(zpath) == "zip":
                    await asyncio.to_thread(load_gtfs_zip, zpath, s.static_db)
                else:  # prebuilt database: no parsing, just unpack
                    counts = await asyncio.to_thread(install_prebuilt_db, zpath, s.static_db)
                    log.info("installed prebuilt static database %s", counts)
                log.info("static database ready in %.1fs", time.time() - t0)
                zpath.unlink(missing_ok=True)
            else:
                log.warning("no static GTFS configured: map works, ETAs/stops disabled")
        if s.static_db.exists():
            self.static = StaticData(s.static_db)

    # ------------------------------------------------------------ workers
    def _on_batch(self, vehicles) -> None:
        assert self.pipeline and self.hub
        self.hub.publish(self.pipeline.process(vehicles))
        self.ready = True

    async def _maintenance(self) -> None:
        assert self.pipeline and self.hub and self.model
        while True:
            await asyncio.sleep(15)
            try:
                gone = self.pipeline.expire(time.time(), self.settings.stale_after_s)
                if gone:
                    self.hub.publish([], gone)
                if self.pipeline.last_batch_wall:
                    M.FEED_AGE.set(time.time() - self.pipeline.last_batch_wall)
                await asyncio.to_thread(self.model.flush)
            except Exception:
                log.exception("maintenance error")

    def _warmup(self) -> None:
        """Pre-train the ETA model on a simulated history (sim mode only)."""

        s = self.settings
        assert self.model and self.static
        if self.model.observations >= WARMUP_MIN_OBS:
            return
        now = time.time()
        t0 = now - s.sim_warmup_hours * 3600
        sim = FleetSim(self.net, min(s.sim_vehicles, 150), s.sim_seed + 1, t0)
        pipe = Pipeline(VehicleStore(s.h3_res), self.static, self.model, s.geo_bbox)
        ts = t0
        while ts < now - 60:
            ts += 60
            pipe.process(sim.step(ts))
        self.model.flush()
        log.info("simulated warm-up done: %d observations", self.model.observations)

    async def _load_static_bg(self) -> None:
        """Live mode: load the (large) static feed without blocking startup, so the map and the
        health check are up immediately; stops, ETAs and planning light up when this finishes."""
        assert self.pipeline
        retry = 30.0
        while True:
            self.static_status, self.static_error = "loading", None
            try:
                t0 = time.time()
                await self.prepare_static()
                if self.static:
                    self.pipeline.static = self.static
                    self.static_status = "ready"
                    log.info("static data ready in %.0fs", time.time() - t0)
                else:
                    self.static_status = "missing"
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.static_status, self.static_error = "error", f"{type(exc).__name__}: {exc}"
                log.exception("static GTFS load failed; retrying in %.0fs", retry)
                await asyncio.sleep(retry)
                retry = min(900.0, retry * 2)

    async def start(self) -> None:
        s = self.settings
        s.data_dir.mkdir(parents=True, exist_ok=True)
        self.model = SpeedModel(s.speeds_db)
        self.pipeline = Pipeline(self.store, None, self.model, s.geo_bbox)
        self.hub = Hub(
            self.store,
            s.h3_res,
            s.max_cells_per_client,
            s.client_queue_size,
            s.send_timeout_s,
            s.max_clients,
            info={"mode": s.mode, "h3_res": s.h3_res, "version": __version__},
        )
        if s.mode == "sim":  # small and fast: finish before serving
            await self.prepare_static()
            self.static_status = "ready" if self.static else "missing"
            self.pipeline.static = self.static
            if self.static:
                await asyncio.to_thread(self._warmup)
        else:
            self.tasks.append(asyncio.create_task(self._load_static_bg()))
        self.bus.subscribe(self._on_batch)
        await self.bus.start()
        if s.ingest_enabled:
            if s.mode == "sim":
                sim = FleetSim(self.net, s.sim_vehicles, s.sim_seed)
                self.tasks.append(asyncio.create_task(sim_loop(sim, self.bus, s.poll_interval_s, self.feed_state)))
            else:
                self.feed = FeedClient(s.vehicle_positions_url, s.otd_api_key, ts_offset_s=s.feed_ts_offset_s)
                self.tasks.append(
                    asyncio.create_task(poll_loop(self.feed, self.bus, s.poll_interval_s, self.feed_state))
                )
        self.tasks.append(asyncio.create_task(self._maintenance()))
        log.info("started in %s mode (ingest=%s)", s.mode, s.ingest_enabled)

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        for t in self.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if self.hub:
            for c in list(self.hub.clients):
                await self.hub.remove(c)
        await self.bus.stop()
        if getattr(self, "feed", None):
            await self.feed.aclose()
        if self.model:
            self.model.close()


def _service_worker_source() -> str:
    """static/sw.js with __BUILD__ (hash of the app files) and __SHELL__ (what to pre-cache) filled in."""
    files = sorted(p for p in STATIC_DIR.rglob("*") if p.is_file() and p.name != "sw.js" and "LICENSE" not in p.name)
    stamp = hashlib.sha1(f"{__version__}".encode())
    for p in files:
        st = p.stat()
        stamp.update(f"{p.name}:{st.st_size}:{int(st.st_mtime)}".encode())
    shell = ["/"] + ["/static/" + p.relative_to(STATIC_DIR).as_posix() for p in files if not p.name.endswith(".txt")]
    return (
        (STATIC_DIR / "sw.js").read_text()
        .replace("__BUILD__", stamp.hexdigest()[:12])
        .replace("__SHELL__", orjson.dumps(shell).decode())
    )


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    try:
        w, s, e, n = (float(x) for x in bbox.split(","))
    except ValueError:
        raise HTTPException(400, "bbox must be 'west,south,east,north'") from None
    if not (-180 <= w <= 180 and -180 <= e <= 180 and -90 <= s <= 90 and -90 <= n <= 90):
        raise HTTPException(400, "bbox out of range")
    return w, s, e, n


def _parse_point(raw: str, name: str, bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    try:
        lat, lon = (float(x) for x in raw.split(","))
    except ValueError:
        raise HTTPException(400, f"{name} must be 'lat,lon'") from None
    w, s, e, n = bbox
    if not (s <= lat <= n and w <= lon <= e):
        raise HTTPException(400, f"{name} is outside the supported area (Delhi NCR)")
    return lat, lon


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        rt = Runtime(settings)
        app.state.rt = rt
        await rt.start()
        yield
        await rt.stop()

    app = FastAPI(title="Delhi Bus Tracker", version=__version__, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    if settings.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins), allow_methods=["GET"])

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    def rt_of(request_or_ws) -> Runtime:
        return request_or_ws.app.state.rt

    # ------------------------------------------------------------ ops
    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request):
        rt = rt_of(request)
        # Live mode: if the portal is down at boot we still want to be "up" (degraded), otherwise the
        # platform restart-loops us during every upstream outage.
        grace = rt.settings.mode == "live" and time.time() - rt.started_at > 45
        if not rt.ready and not grace:
            return JSONResponse({"status": "starting"}, status_code=503)
        return {
            "status": "ready" if rt.ready else "degraded",
            "vehicles": len(rt.store),
            "static": rt.static_status,
        }

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        return Response(generate_latest(M.REGISTRY), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/stats")
    async def stats(request: Request):
        rt = rt_of(request)
        p = rt.pipeline
        assert p and rt.hub and rt.model
        age = round(time.time() - p.last_batch_wall, 1) if p.last_batch_wall else None
        return {
            "version": __version__,
            "mode": rt.settings.mode,
            "uptime_s": round(time.time() - rt.started_at),
            "vehicles": len(rt.store),
            "tracked_on_route": len(p.tracks),
            "h3_cells_occupied": len(rt.store.by_cell),
            "h3_res": rt.settings.h3_res,
            "ws_clients": len(rt.hub.clients),
            "feed_age_s": age,
            "feed_last_error": rt.feed_state.get("last_error"),
            "static": rt.static.counts() if rt.static else None,
            "static_status": rt.static_status,
            "static_error": rt.static_error,
            "feed": {
                "last_batch": p.last_batch,
                "trip_matched": p.match_modes["trip"],
                "route_matched": p.match_modes["route"],
                "last_error": rt.feed_state.get("last_error"),
                "last_ok_age_s": round(time.time() - rt.feed_state["last_ok"], 1)
                if "last_ok" in rt.feed_state
                else None,
            },
            "eta_model": {"observations": rt.model.observations, "stats": len(rt.model.stats)},
            "eta_accuracy": p.accuracy(),
        }

    # ------------------------------------------------------------ REST
    @app.get("/api/vehicles")
    async def vehicles(
        request: Request,
        bbox: str | None = None,
        route: str | None = None,
        limit: int = Query(5000, le=20000),
    ):
        rt = rt_of(request)
        from .geo import cells_for_bbox

        if bbox:
            w, s, e, n = _parse_bbox(bbox)
            cells = cells_for_bbox(w, s, e, n, rt.settings.h3_res, rt.settings.max_cells_per_client)
            vs = [v for v in rt.store.in_cells(cells) if s <= v.lat <= n and w <= v.lon <= e]
        else:
            vs = list(rt.store.vehicles.values())
        if route:
            vs = [v for v in vs if v.route_id == route]
        return {"count": len(vs), "vehicles": [v.to_wire() for v in vs[:limit]]}

    @app.get("/api/vehicles/{vehicle_id}")
    async def vehicle(request: Request, vehicle_id: str, stops: int = Query(15, ge=1, le=100)):
        rt = rt_of(request)
        assert rt.pipeline
        d = rt.pipeline.vehicle_detail(vehicle_id, max_stops=stops)
        if d is None:
            raise HTTPException(404, "vehicle not found")
        return d

    @app.get("/api/stops")
    async def stops(request: Request, bbox: str, limit: int = Query(600, le=2000)):
        rt = rt_of(request)
        if not rt.static:
            return {"stops": []}
        w, s, e, n = _parse_bbox(bbox)
        return {"stops": rt.static.stops_in_bbox(w, s, e, n, limit)}

    @app.get("/api/stops/all")
    async def stops_all(request: Request):
        """All stops, compact. Cached per static load; the client draws them as one layer."""
        rt = rt_of(request)
        if not rt.static:
            return {"stops": []}
        cached = getattr(rt, "_all_stops", None)
        if cached is None or cached[0] is not rt.static:
            cached = (rt.static, await asyncio.to_thread(rt.static.all_stops))
            rt._all_stops = cached
        return JSONResponse({"stops": cached[1]}, headers={"Cache-Control": "public, max-age=300"})

    @app.get("/api/stops/{stop_id}/arrivals")
    async def arrivals(request: Request, stop_id: str):
        rt = rt_of(request)
        assert rt.pipeline
        stop = rt.static.stop(stop_id) if rt.static else None
        if stop is None:
            raise HTTPException(404, "stop not found")
        return {
            "stop": stop,
            "generated_at": int(time.time()),
            "arrivals": [asdict(a) for a in rt.pipeline.arrivals_at_stop(stop_id)],
        }

    @app.get("/api/routes")
    async def routes(request: Request):
        rt = rt_of(request)
        return {"routes": rt.static.routes() if rt.static else []}

    @app.get("/api/routes/search")
    async def route_search(
        request: Request, q: str = Query(min_length=1, max_length=20), limit: int = Query(20, le=50)
    ):
        """Bus numbers matching what the rider typed, with how many buses are running on each."""
        rt = rt_of(request)
        assert rt.pipeline
        found = rt.static.search_routes(q.strip(), limit) if rt.static else []
        by_route = rt.pipeline.buses_by_route()
        return {"routes": [{**r, "buses": by_route.get(r["route_id"], 0)} for r in found]}

    @app.get("/api/routes/{route_key}")
    async def route_detail(request: Request, route_key: str):
        rt = rt_of(request)
        assert rt.pipeline
        r = rt.static.find_route(route_key) if rt.static else None
        if r is None and rt.static:
            r = next(iter(rt.static.routes_for_number(route_key)), None)
        d = rt.pipeline.route_detail(r["route_id"]) if r else None
        if d is None:
            raise HTTPException(404, "no such bus number")
        return d

    @app.get("/api/stops/search")
    async def stop_search(request: Request, q: str = Query(min_length=2, max_length=60), limit: int = Query(8, le=20)):
        rt = rt_of(request)
        return {"stops": rt.static.search_stops(q.strip(), limit) if rt.static else []}

    @app.get("/api/plan")
    async def plan_trip(
        request: Request,
        origin: str = Query(alias="from"),
        to: str = Query(),
        depart: str = "now",
        route: str | None = Query(None, max_length=20),
    ):
        """Door-to-door options. `depart` is "now" or a unix timestamp within the next 48 h."""
        rt = rt_of(request)
        assert rt.pipeline
        a = _parse_point(origin, "from", rt.settings.geo_bbox)
        b = _parse_point(to, "to", rt.settings.geo_bbox)
        now = time.time()
        when = None
        if depart != "now":
            try:
                when = float(depart)
            except ValueError:
                raise HTTPException(400, "depart must be 'now' or a unix timestamp") from None
            if when < now - 300 or when > now + MAX_HORIZON_S:
                raise HTTPException(400, "depart must be within the next 48 hours")
        return plan(rt.pipeline, a, b, when, now, route)

    @app.get("/api/track/{vehicle_id}")
    async def track(request: Request, vehicle_id: str, dest: str | None = Query(None, max_length=40)):
        """Rider's view of one bus: next stop, optional destination stop, progress, status."""
        rt = rt_of(request)
        assert rt.pipeline
        d = rt.pipeline.track(vehicle_id, dest)
        if d is None:
            raise HTTPException(404, "vehicle not reporting")
        return d

    # ------------------------------------------------------------ WebSocket
    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket):
        rt = rt_of(websocket)
        origin = websocket.headers.get("origin")
        if origin and rt.settings.cors_origins:
            host = websocket.headers.get("host", "")
            if origin not in rt.settings.cors_origins and not origin.endswith("//" + host):
                await websocket.close(code=1008)
                return
        await websocket.accept()
        assert rt.hub
        client = rt.hub.add(websocket)
        if client is None:
            await websocket.close(code=1013)
            return
        try:
            while True:
                raw = await websocket.receive_text()
                if len(raw) > 4096:
                    await websocket.close(code=1009)
                    return
                try:
                    msg = orjson.loads(raw)
                    op = msg.get("op")
                    if op == "sub":
                        bbox = [float(x) for x in msg["bbox"]]
                        if len(bbox) != 4 or not (
                            -180 <= min(bbox[0], bbox[2])
                            and max(bbox[0], bbox[2]) <= 180
                            and -90 <= min(bbox[1], bbox[3])
                            and max(bbox[1], bbox[3]) <= 90
                        ):
                            continue
                        routes_f = msg.get("routes")
                        if routes_f is not None:
                            routes_f = [str(r) for r in routes_f][:50]
                        rt.hub.subscribe(client, bbox, routes_f)
                    elif op == "ping":
                        rt.hub._enqueue(client, b'{"t":"pong"}')
                except (orjson.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue  # ignore malformed client messages
        except WebSocketDisconnect:
            pass
        finally:
            await rt.hub.remove(client)

    # ------------------------------------------------------------ UI
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/.well-known/assetlinks.json", include_in_schema=False)
    async def asset_links():
        """Digital Asset Links: proves this site and the Android app belong together, so the app opens the
        site full-screen with no browser bar. Set ANDROID_PACKAGE and ANDROID_SHA256 (comma separated)."""
        s = settings
        if not (s.android_package and s.android_sha256):
            raise HTTPException(404, "Android app not configured (ANDROID_PACKAGE / ANDROID_SHA256)")
        return JSONResponse(
            [
                {
                    "relation": ["delegate_permission/common.handle_all_urls"],
                    "target": {
                        "namespace": "android_app",
                        "package_name": s.android_package,
                        "sha256_cert_fingerprints": list(s.android_sha256),
                    },
                }
            ],
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        """Root-scope service worker, stamped with a build id (so a new deploy is noticed) and the file list."""
        return Response(
            _service_worker_source(),
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
