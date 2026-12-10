from __future__ import annotations

import fnmatch
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal

from .models import Agent
from .parsers import antigravity, claude, codex
from .store import Store

PARSERS: dict = {"claude": claude, "codex": codex, "antigravity": antigravity}


@dataclass(frozen=True)
class ExtraSource:
    agent: Agent
    root_of: Callable[[Path], Path]  # derives this source's root from the agent's main root
    globs: list
    parse: Callable


# Additional per-agent file sources (Antigravity quota cut-offs live in ~/.gemini/.../log).
EXTRA_SOURCES = [
    ExtraSource("antigravity", lambda root: root.parent / "log", antigravity.LOG_GLOBS,
                antigravity.parse_quota_log),
]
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
    error_count: int = 0


def _canon(agent: Agent, path: Path) -> Path:
    if agent == "antigravity":
        for suf in ("-wal", "-shm"):
            if path.name.endswith(suf):
                return path.with_name(path.name[: -len(suf)])
    return path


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
        self._errors: dict[Path, str] = {}  # per-file latest hard error
        self._warnings: dict[Path, tuple[str, int]] = {}  # per-file parse errors with some turns
        # per-file data facts (e.g. no token counts); persisted in the cursors table
        self._notices: dict[Path, str] = {s: n for s, n in
                                          ((Path(k), v) for k, v in store.get_notes().items())}

    def _sources(self, agent: Agent) -> list[tuple[Path, list, Callable]]:
        """(root, globs, parse_fn) for the agent's main parser plus any extra sources."""
        mod, root = PARSERS.get(agent), self.roots.get(agent)
        if mod is None or root is None:
            return []
        out = [(root, mod.GLOBS, mod.parse)]
        out += [(x.root_of(root), x.globs, x.parse) for x in EXTRA_SOURCES if x.agent == agent]
        return out

    def watch_roots(self) -> list[tuple[Agent, Path]]:
        return [(a, r) for a in self.roots for r, _, _ in self._sources(a)]

    def _source_for(self, agent: Agent, path: Path):
        path = _canon(agent, path)
        for root, globs, fn in self._sources(agent):
            try:
                parts = path.relative_to(root).parts
            except ValueError:
                continue
            for g in globs:
                gp = g.split("/")
                if len(gp) == len(parts) and all(
                    fnmatch.fnmatchcase(a, b) for a, b in zip(parts, gp)
                ):
                    return fn
        return None

    def matches(self, agent: Agent, path: Path) -> bool:
        """True if path (-wal/-shm mapped to .db) matches one of the parser's GLOBS."""
        return self._source_for(agent, path) is not None

    def _files(self, agent: Agent) -> list[Path]:
        seen: dict[Path, float] = {}
        for root, globs, _ in self._sources(agent):
            if not root.is_dir():
                continue
            for g in globs:
                for p in root.glob(g):
                    try:
                        if p.is_file():
                            seen[p] = p.stat().st_mtime
                    except OSError:
                        continue
        return sorted(seen, key=lambda p: seen[p], reverse=True)

    def _refresh_state(self, agent: Agent) -> None:
        st = self.status.setdefault(agent, AgentStatus())
        for d in (self._errors, self._warnings, self._notices):
            for p in [p for p in d if not p.exists()]:
                del d[p]
        errs = [m for p, m in self._errors.items() if p.is_relative_to(self.roots[agent])] \
            if agent in self.roots else []
        if errs:
            st.state, st.last_error = "error", errs[-1]
            st.error_count = len(errs) + sum(c for _, c in self._warnings.values())
            return
        warns = [w for p, w in self._warnings.items() if p.is_relative_to(self.roots[agent])] \
            if agent in self.roots else []
        notes = [p for p in self._notices if p.is_relative_to(self.roots[agent])] \
            if agent in self.roots else []
        if warns:
            st.last_error = warns[-1][0]
        elif notes:
            st.last_error = f"{len(notes)} conversations without token data"
        else:
            st.last_error = None
        st.error_count = sum(c for _, c in warns) + len(notes)
        now = datetime.now(timezone.utc)
        st.state = "live" if st.last_seen and now - st.last_seen < LIVE_WINDOW else "idle"

    def ingest_file(self, agent: Agent, path: Path) -> int:
        with self._lock:
            n = self._ingest_file(agent, path)
            self._refresh_state(agent)
            return n

    def _ingest_file(self, agent: Agent, path: Path) -> int:
        path = _canon(agent, path)
        parse_fn = self._source_for(agent, path)
        if parse_fn is None:
            return 0
        key = str(path)
        try:
            size = _size(agent, path)
            rec = self.store.get_cursor(key)
            cursor = rec[0] if rec else 0
            if cursor == -1:
                return 0
            if rec is not None and rec[1] == size:
                return 0
            if rec is not None and size < rec[1]:
                cursor = 0
            if cursor > size:
                cursor = 0
            r = parse_fn(path, cursor)
            n = self.store.add(r)
            if r.errors and r.new_cursor == cursor and not r.turns:
                pass  # failed read (e.g. locked DB): leave size unrecorded so the next tick retries
            else:
                self.store.set_cursor(key, r.new_cursor, size, r.warnings[0] if r.warnings else None)
        except Exception as e:  # noqa: BLE001 - parser failures must not abort scan
            self._errors[path] = f"{type(e).__name__}: {str(e)[:100]}"
            return 0
        self._errors.pop(path, None)
        if r.warnings:
            self._notices[path] = r.warnings[0]
        else:
            self._notices.pop(path, None)
        if r.errors:
            msg = f"{len(r.errors)} parse error(s): {r.errors[0][:100]}"
            if r.turns:
                self._warnings[path] = (msg, len(r.errors))
            else:
                self._errors[path] = msg
        else:
            self._warnings.pop(path, None)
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
