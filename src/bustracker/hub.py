"""WebSocket fan-out.

Scaling properties
------------------
* **Spatial routing.** Each client subscribes to a viewport, which the server converts to a
  set of H3 cells. The hub keeps an inverted index `cell -> {clients}`, so routing one
  vehicle update costs O(subscribers of that cell), not O(all clients).
* **Serialize once.** Every vehicle row is JSON-encoded a single time per batch; a client's
  frame is just a byte-join of the rows it needs.
* **Bounded queues + resync.** Each client has a small queue. A client that can't keep up
  has its queue discarded and receives a fresh snapshot of its viewport instead of an
  ever-growing backlog (deltas are superseded by newer state anyway). A client that blocks
  a send past `send_timeout_s` is disconnected.
* **Cleanup of leavers.** When a vehicle moves from a subscribed cell into an unsubscribed
  one the client is told to remove it, so ghost markers never linger.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

import orjson

from . import metrics as M
from .geo import cells_for_bbox
from .models import Vehicle
from .pipeline import Update
from .state import VehicleStore

log = logging.getLogger(__name__)

_RESYNC = b""  # queue sentinel: "rebuild my viewport snapshot at send time"


@dataclass(eq=False)
class Client:
    ws: object  # a Starlette WebSocket (or any object with `async send_text(str)`)
    cells: frozenset[str] = frozenset()
    routes: frozenset[str] | None = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=16))
    writer: asyncio.Task | None = None
    ops: float = 20.0  # token bucket for subscription changes
    ops_ts: float = field(default_factory=time.monotonic)
    closed: bool = False


class Hub:
    def __init__(
        self,
        store: VehicleStore,
        h3_res: int,
        max_cells: int = 1500,
        queue_size: int = 16,
        send_timeout_s: float = 5.0,
        max_clients: int = 5000,
        info: dict | None = None,
    ):
        self.store = store
        self.h3_res = h3_res
        self.max_cells = max_cells
        self.queue_size = queue_size
        self.send_timeout_s = send_timeout_s
        self.max_clients = max_clients
        self.info = info or {}
        self.clients: set[Client] = set()
        self.cell_index: dict[str, set[Client]] = defaultdict(set)

    # ------------------------------------------------------------------ lifecycle
    def add(self, ws: object) -> Client | None:
        if len(self.clients) >= self.max_clients:
            return None
        c = Client(ws=ws, queue=asyncio.Queue(maxsize=self.queue_size))
        self.clients.add(c)
        M.WS_CLIENTS.set(len(self.clients))
        c.writer = asyncio.create_task(self._writer(c))
        self._enqueue(c, orjson.dumps({"t": "hello", **self.info}))
        return c

    async def remove(self, c: Client) -> None:
        c.closed = True
        self._unindex(c)
        self.clients.discard(c)
        M.WS_CLIENTS.set(len(self.clients))
        if c.writer:
            c.writer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await c.writer

    def _unindex(self, c: Client) -> None:
        for cell in c.cells:
            subs = self.cell_index.get(cell)
            if subs:
                subs.discard(c)
                if not subs:
                    del self.cell_index[cell]
        c.cells = frozenset()

    # ------------------------------------------------------------------ subscriptions
    def subscribe(self, c: Client, bbox: Iterable[float], routes: Iterable[str] | None = None) -> bool:
        """(Re)subscribe a client to a viewport. Returns False if rate-limited."""
        now = time.monotonic()
        c.ops = min(20.0, c.ops + (now - c.ops_ts) * 2.0)
        c.ops_ts = now
        if c.ops < 1.0:
            return False
        c.ops -= 1.0
        w, s, e, n = (float(x) for x in bbox)
        cells = frozenset(cells_for_bbox(w, s, e, n, self.h3_res, self.max_cells))
        self._unindex(c)
        c.cells = cells
        for cell in cells:
            self.cell_index[cell].add(c)
        c.routes = frozenset(routes) if routes else None
        self._enqueue(c, _RESYNC)  # snapshot of the new viewport
        return True

    # ------------------------------------------------------------------ publishing
    def publish(self, updates: list[Update], removed: list[Vehicle] | None = None) -> None:
        if not self.clients or (not updates and not removed):
            return
        t0 = time.perf_counter()
        rows: dict[Client, list[bytes]] = defaultdict(list)
        gone: dict[Client, list[str]] = defaultdict(list)
        index = self.cell_index

        for u in updates:
            v = u.vehicle
            new_subs = index.get(v.cell)
            old_subs = index.get(u.old_cell) if u.old_cell and u.old_cell != v.cell else None
            if not new_subs and not old_subs:
                continue
            frag = orjson.dumps(v.to_wire())  # serialised once, shared by all clients
            if new_subs:
                for c in new_subs:
                    if c.routes is None or v.route_id in c.routes:
                        rows[c].append(frag)
            if old_subs:
                for c in old_subs:
                    if not new_subs or c not in new_subs:
                        gone[c].append(v.id)
        for v in removed or ():
            for c in index.get(v.cell, ()):
                gone[c].append(v.id)

        now = int(time.time())
        for c in rows.keys() | gone.keys():
            body = b",".join(rows.get(c, ()))
            rm = orjson.dumps(gone[c]) if c in gone else b"[]"
            self._enqueue(c, b'{"t":"d","ts":%d,"v":[%s],"r":%s}' % (now, body, rm))
        M.FANOUT_SECONDS.observe(time.perf_counter() - t0)

    def _enqueue(self, c: Client, item: bytes) -> None:
        if c.closed:
            return
        try:
            c.queue.put_nowait(item)
        except asyncio.QueueFull:
            # Slow consumer: throw away the backlog, send one fresh snapshot instead.
            while not c.queue.empty():
                c.queue.get_nowait()
            c.queue.put_nowait(_RESYNC)
            M.WS_RESYNCS.inc()

    def snapshot_for(self, c: Client) -> bytes:
        vs = self.store.in_cells(c.cells, set(c.routes) if c.routes else None)
        body = b",".join(orjson.dumps(v.to_wire()) for v in vs)
        return b'{"t":"s","ts":%d,"v":[%s]}' % (int(time.time()), body)

    async def _writer(self, c: Client) -> None:
        try:
            while True:
                item = await c.queue.get()
                if item is _RESYNC or item == _RESYNC:
                    item = self.snapshot_for(c)
                await asyncio.wait_for(c.ws.send_text(item.decode()), self.send_timeout_s)  # type: ignore[attr-defined]
                M.WS_SENT.inc()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # timeout or broken socket
            if isinstance(exc, TimeoutError):
                M.WS_DISCONNECTS.inc()
            c.closed = True
            with contextlib.suppress(Exception):
                await c.ws.close()  # type: ignore[attr-defined]
