"""WebSocket fan-out load test.

    python scripts/loadtest.py --url ws://localhost:8000/ws --clients 1000 --seconds 30

Opens N clients, each subscribed to a random viewport over Delhi, and reports what they
received. Run the server with a short POLL_INTERVAL_S to stress it harder than the real feed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time

import websockets


async def client(url: str, stop: float, stats: dict, i: int) -> None:
    cx, cy = random.uniform(77.05, 77.35), random.uniform(28.50, 28.72)
    w = random.uniform(0.03, 0.15)
    bbox = [cx - w, cy - w * 0.7, cx + w, cy + w * 0.7]
    try:
        async with websockets.connect(url, max_size=2**22) as ws:
            await ws.send(json.dumps({"op": "sub", "bbox": bbox}))
            stats["connected"] += 1
            while time.time() < stop:
                try:
                    raw = await asyncio.wait_for(ws.recv(), 5)
                except TimeoutError:
                    continue
                stats["msgs"] += 1
                stats["bytes"] += len(raw)
                m = json.loads(raw)
                if m["t"] == "d" and m["v"]:
                    stats["lag"].append(time.time() - m["ts"])
    except Exception as exc:
        stats["errors"] += 1
        stats["last_error"] = repr(exc)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://localhost:8000/ws")
    ap.add_argument("--clients", type=int, default=500)
    ap.add_argument("--seconds", type=int, default=20)
    ap.add_argument("--ramp", type=float, default=5.0, help="seconds over which to connect")
    a = ap.parse_args()
    stats = {"connected": 0, "msgs": 0, "bytes": 0, "errors": 0, "lag": [], "last_error": None}
    stop = time.time() + a.ramp + a.seconds
    tasks = []
    for i in range(a.clients):
        tasks.append(asyncio.create_task(client(a.url, stop, stats, i)))
        await asyncio.sleep(a.ramp / a.clients)
    await asyncio.gather(*tasks)
    lag = sorted(stats["lag"])
    dur = a.seconds
    print(f"clients connected : {stats['connected']}/{a.clients}  errors: {stats['errors']} {stats['last_error'] or ''}")
    print(f"messages          : {stats['msgs']:,}  ({stats['msgs'] / dur:,.0f}/s)")
    print(f"bandwidth         : {stats['bytes'] / dur / 1e6:.2f} MB/s total, {stats['bytes'] / dur / 1e3 / max(1, a.clients):.1f} KB/s per client")
    if lag:
        print(f"delta age at recv : p50={statistics.median(lag):.2f}s p95={lag[int(len(lag) * .95)]:.2f}s (1 s timestamp resolution)")


if __name__ == "__main__":
    asyncio.run(main())
