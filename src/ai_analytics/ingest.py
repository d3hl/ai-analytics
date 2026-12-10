from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal

from .models import Agent
from .parsers import claude, codex
from .store import Store

PARSERS: dict = {"claude": claude, "codex": codex}  # Task 6 adds antigravity
LIVE_WINDOW = timedelta(minutes=10)


def default_roots() -> dict[Agent, Path]:
    home = Path.home()
    return {
        "claude": home / ".claude" / "projects",
        "codex": home / ".codex" / "sessions",
        "antigravity": home / ".gemini" / "antigravity-cli" / "conversations",
    }


@dataclass
class AgentStatus:
    state: Literal["live", "idle", "error", "importing"] = "idle"
    last_seen: datetime | None = None
    fields: frozenset[str] = frozenset()
    done: int = 0
    total: int = 0
    last_error: str | None = None


def _size(agent: Agent, path: Path) -> int:
    n = path.stat().st_size
    if agent == "antigravity":
        wal = path.with_name(path.name + "-wal")
        try:
            n += wal.stat().st_size
        except OSError:
            pass
    return n


class Ingestor:
    def __init__(self, store: Store, roots: dict[Agent, Path]):
        self.store = store
        self.roots = roots
        self.status: dict[Agent, AgentStatus] = {a: AgentStatus() for a in roots}
        self._lock = threading.RLock()
        self._errors: dict[Path, str] = {}  # per-file latest error

    def _files(self, agent: Agent) -> list[Path]:
        mod = PARSERS.get(agent)
        root = self.roots.get(agent)
        if mod is None or root is None or not root.is_dir():
            return []
        seen: dict[Path, float] = {}
        for g in mod.GLOBS:
            for p in root.glob(g):
                try:
                    if p.is_file():
                        seen[p] = p.stat().st_mtime
                except OSError:
                    continue
        return sorted(seen, key=lambda p: seen[p], reverse=True)

    def _refresh_state(self, agent: Agent) -> None:
        st = self.status.setdefault(agent, AgentStatus())
        for p in [p for p in self._errors if not p.exists()]:
            del self._errors[p]
        errs = [m for p, m in self._errors.items() if p.is_relative_to(self.roots[agent])] \
            if agent in self.roots else []
        if errs:
            st.state, st.last_error = "error", errs[-1]
            return
        st.last_error = None
        now = datetime.now(timezone.utc)
        st.state = "live" if st.last_seen and now - st.last_seen < LIVE_WINDOW else "idle"

    def ingest_file(self, agent: Agent, path: Path) -> int:
        with self._lock:
            n = self._ingest_file(agent, path)
            self._refresh_state(agent)
            return n

    def _ingest_file(self, agent: Agent, path: Path) -> int:
        mod = PARSERS.get(agent)
        if mod is None:
            return 0
        if agent == "antigravity" and path.name.endswith("-wal"):
            path = path.with_name(path.name[: -len("-wal")])
        key = str(path)
        try:
            size = _size(agent, path)
            rec = self.store.get_cursor(key)
            cursor = rec[0] if rec else 0
            if cursor == -1:
                return 0
            if rec is not None and rec[1] == size:
                return 0
            if cursor > size:
                cursor = 0
            r = mod.parse(path, cursor)
            n = self.store.add(r)
            self.store.set_cursor(key, r.new_cursor, size)
        except Exception as e:  # noqa: BLE001 - parser failures must not abort scan
            self._errors[path] = f"{type(e).__name__}: {str(e)[:100]}"
            return 0
        self._errors.pop(path, None)
        st = self.status.setdefault(agent, AgentStatus())
        st.fields = st.fields | r.fields_provided
        if r.turns:
            newest = max(t.ts for t in r.turns)
            if st.last_seen is None or newest > st.last_seen:
                st.last_seen = newest
        return n

    def scan(self, on_progress: Callable[[Agent, int, int], None] | None = None) -> set[Agent]:
        changed: set[Agent] = set()
        with self._lock:
            for agent in list(self.roots):
                files = self._files(agent)
                st = self.status.setdefault(agent, AgentStatus())
                st.total, st.done, st.state = len(files), 0, "importing"
                for i, p in enumerate(files, 1):
                    if self._ingest_file(agent, p) > 0:
                        changed.add(agent)
                    st.done = i
                    if on_progress:
                        on_progress(agent, i, len(files))
                self._refresh_state(agent)
        return changed
