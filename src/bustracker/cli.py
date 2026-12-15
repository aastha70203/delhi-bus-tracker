"""Command line entry point: `bustracker serve | load-gtfs | build-static | sim-gtfs | backtest`."""

from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="bustracker")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the web server")
    s.add_argument("--host", default="0.0.0.0")  # noqa: S104
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--workers", type=int, default=1)

    lg = sub.add_parser("load-gtfs", help="load a static GTFS zip into the runtime database")
    lg.add_argument("zip")
    lg.add_argument("--db", default="./data/static.sqlite")

    bs = sub.add_parser("build-static", help="build a gzipped, ready-to-use static database from a GTFS zip")
    bs.add_argument("zip")
    bs.add_argument("out", help="output file, e.g. static.sqlite.gz")

    sg = sub.add_parser("sim-gtfs", help="write the simulator's GTFS feed to a zip")
    sg.add_argument("out")

    bt = sub.add_parser("backtest", help="benchmark the ETA model against a baseline")
    bt.add_argument("--train-days", type=int, default=1)

    a = p.parse_args(argv)
    if a.cmd == "serve":
        import uvicorn

        uvicorn.run(
            "bustracker.app:create_app",
            factory=True,
            host=a.host,
            port=a.port,
            workers=a.workers,
            proxy_headers=True,
            forwarded_allow_ips="*",
            ws_ping_interval=20,
            ws_ping_timeout=20,
            log_level="info",
        )
    elif a.cmd == "load-gtfs":
        from .gtfs_static import load_gtfs_zip

        print(load_gtfs_zip(a.zip, a.db))
    elif a.cmd == "build-static":
        import tempfile
        from pathlib import Path

        from .gtfs_static import export_prebuilt_db, load_gtfs_zip

        with tempfile.TemporaryDirectory() as d:
            print(load_gtfs_zip(a.zip, Path(d) / "static.sqlite"))
            size = export_prebuilt_db(Path(d) / "static.sqlite", a.out)
        print(f"wrote {a.out} ({size / 1e6:.1f} MB). Host it privately and point GTFS_STATIC_URL at it.")
    elif a.cmd == "sim-gtfs":
        from .simulator import build_network, write_gtfs_zip

        write_gtfs_zip(build_network(), a.out)
        print("wrote", a.out)
    elif a.cmd == "backtest":
        from .backtest import run_backtest

        print(run_backtest(train_days=a.train_days).table())


if __name__ == "__main__":
    main()
