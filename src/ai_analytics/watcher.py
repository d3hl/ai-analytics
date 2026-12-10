from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .ingest import Ingestor
from .models import Agent

DEBOUNCE_S = 1.0
FALLBACK_S = 60.0


def start_watcher(
    ingestor: Ingestor,
    on_change: Callable[[set[Agent]], None],
    debounce: float = DEBOUNCE_S,
    fallback: float = FALLBACK_S,
) -> Callable[[], None]:
    pending: dict[Path, Agent] = {}
    plock = threading.Lock()
    timer: list[threading.Timer | None] = [None]
    stop_ev = threading.Event()

    def notify(agents: set[Agent]) -> None:
        if agents:
            on_change(agents)

    def flush() -> None:
        with plock:
            items = list(pending.items())
            pending.clear()
        changed: set[Agent] = set()
        for p, a in items:
            try:
                if ingestor.ingest_file(a, p) > 0:
                    changed.add(a)
            except Exception:  # noqa: BLE001
                pass
        notify(changed)

    def queue(agent: Agent, path: Path) -> None:
        if agent == "antigravity" and path.name.endswith("-wal"):
            path = path.with_name(path.name[: -len("-wal")])
        with plock:
            pending[path] = agent
            if timer[0]:
                timer[0].cancel()
            if stop_ev.is_set():
                return
            t = threading.Timer(debounce, flush)
            t.daemon = True
            timer[0] = t
            t.start()

    class H(FileSystemEventHandler):
        def __init__(self, agent: Agent):
            self.agent = agent

        def on_any_event(self, event):
            if event.is_directory:
                return
            for attr in ("src_path", "dest_path"):
                p = getattr(event, attr, "")
                if p:
                    queue(self.agent, Path(str(p)))

    obs = Observer()
    for agent, root in ingestor.roots.items():
        if root.is_dir():
            obs.schedule(H(agent), str(root), recursive=True)
    obs.start()

    def loop() -> None:
        while not stop_ev.wait(fallback):
            try:
                notify(ingestor.scan())
            except Exception:  # noqa: BLE001
                pass

    fb = threading.Thread(target=loop, name="aa-fallback", daemon=True)
    fb.start()

    def stop() -> None:
        stop_ev.set()
        with plock:
            if timer[0]:
                timer[0].cancel()
        obs.stop()
        obs.join(timeout=5)
        fb.join(timeout=5)

    return stop
