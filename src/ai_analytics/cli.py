from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import tomllib
import webbrowser
from pathlib import Path

import uvicorn

from .ingest import Ingestor, default_roots
from .limits import DEFAULT_RULES_PATH, load_rules
from .pricing import load_prices
from .server import create_app
from .store import Store

HOST = "127.0.0.1"
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = Path.home() / ".local" / "share" / "ai-analytics" / "usage.db"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai-analytics")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the dashboard")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--db", type=Path, default=DEFAULT_DB)
    s.add_argument("--no-open", action="store_true", help="do not open the browser")
    s.add_argument("--prices", type=Path, default=ROOT / "prices.toml")
    s.add_argument("--config", type=Path, default=ROOT / "config.toml")
    s.add_argument("--limits", type=Path, default=DEFAULT_RULES_PATH)
    return p


def _start_background(ingestor: Ingestor, app):
    """Initial scan in a thread (dashboard is usable immediately) plus the watcher."""
    from .watcher import start_watcher

    def run_scan():
        last = [0.0]

        def progress(agent, done, total):
            now = time.monotonic()
            if now - last[0] > 2 or done == total:
                last[0] = now
                app.state.notify({agent})

        try:
            changed = ingestor.scan(progress)
            app.state.notify(changed)
        except Exception as e:  # keep serving
            print(f"initial scan failed: {e}", file=sys.stderr)

    threading.Thread(target=run_scan, name="initial-scan", daemon=True).start()
    return start_watcher(ingestor, app.state.notify)


def _open_when_listening(port: int) -> None:
    def run():
        for _ in range(100):
            try:
                socket.create_connection((HOST, port), timeout=0.2).close()
                webbrowser.open(f"http://{HOST}:{port}/")
                return
            except OSError:
                time.sleep(0.1)

    threading.Thread(target=run, daemon=True).start()


class _Server(uvicorn.Server):
    """End SSE streams on the first exit signal; uvicorn waits on connections before lifespan."""

    def __init__(self, config, on_exit):
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig, frame):
        self._on_exit()
        super().handle_exit(sig, frame)


def _serve(app, port: int) -> None:
    config = uvicorn.Config(app, host=HOST, port=port, log_level="info",
                            timeout_graceful_shutdown=3)
    _Server(config, app.state.begin_shutdown).run()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for flag, path in (("--prices", args.prices), ("--config", args.config),
                       ("--limits", args.limits)):
        if not path.is_file():
            print(f"error: file not found for {flag}: {path}", file=sys.stderr)
            return 2
    prices = load_prices(args.prices)
    config = tomllib.loads(args.config.read_text())
    rules = load_rules(args.limits)
    store = Store(args.db)
    ingestor = Ingestor(store, default_roots())
    app = create_app(store, ingestor, prices, config, prices_path=args.prices, rules=rules)
    stop = _start_background(ingestor, app)
    if not args.no_open:
        _open_when_listening(args.port)
    try:
        _serve(app, args.port)
    finally:
        stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
