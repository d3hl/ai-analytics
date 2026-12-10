from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .models import Agent, ParseResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    agent TEXT NOT NULL, session_id TEXT NOT NULL, turn_key TEXT NOT NULL,
    source TEXT NOT NULL, ts TEXT NOT NULL, model TEXT,
    input INTEGER, output INTEGER, cache_read INTEGER,
    cache_write_5m INTEGER, cache_write_1h INTEGER, reasoning INTEGER,
    is_subagent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (agent, turn_key)
);
CREATE INDEX IF NOT EXISTS turns_session ON turns (agent, session_id);
CREATE INDEX IF NOT EXISTS turns_ts ON turns (ts);
CREATE TABLE IF NOT EXISTS sessions (
    agent TEXT NOT NULL, session_id TEXT NOT NULL, project TEXT, started TEXT,
    PRIMARY KEY (agent, session_id)
);
CREATE TABLE IF NOT EXISTS cutoffs (
    agent TEXT NOT NULL, session_id TEXT NOT NULL, ts TEXT NOT NULL, message TEXT NOT NULL,
    PRIMARY KEY (agent, session_id, ts)
);
CREATE TABLE IF NOT EXISTS vendor_limits (
    agent TEXT NOT NULL, ts TEXT NOT NULL, window_minutes INTEGER NOT NULL,
    used_percent REAL NOT NULL, resets_at TEXT NOT NULL,
    PRIMARY KEY (agent, ts, window_minutes)
);
CREATE TABLE IF NOT EXISTS cursors (
    source TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS calibrations (
    agent TEXT NOT NULL, window TEXT NOT NULL, ts TEXT NOT NULL, percent REAL NOT NULL
);
"""


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        raise ValueError(f"naive datetime not allowed: {dt!r}")
    return dt.astimezone(timezone.utc).isoformat()


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Writer connection: only use under self._lock. Readers use reader().
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self._lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(_SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(cursors)")}
        if "note" not in cols:  # DB created before per-file notices existed
            self.conn.execute("ALTER TABLE cursors ADD COLUMN note TEXT")
        self.conn.commit()

    def reader(self) -> sqlite3.Connection:
        """New read-only connection (WAL: sees only committed data). Caller owns/closes it."""
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.execute("PRAGMA query_only=ON")
        return conn

    def add(self, r: ParseResult) -> int:
        """Store a parse result; returns the count of inserted or changed turns."""
        changed = 0
        with self._lock, self.conn:
            for t in r.turns:
                row = (
                    t.session_id, t.source, _iso(t.ts), t.model, t.input, t.output,
                    t.cache_read, t.cache_write_5m, t.cache_write_1h, t.reasoning,
                    int(t.is_subagent),
                )
                cur = self.conn.execute(
                    "SELECT source, session_id, source, ts, model, input, output, cache_read,"
                    " cache_write_5m, cache_write_1h, reasoning, is_subagent"
                    " FROM turns WHERE agent=? AND turn_key=?",
                    (t.agent, t.turn_key),
                ).fetchone()
                if cur is None:
                    self.conn.execute(
                        "INSERT INTO turns (agent, turn_key, session_id, source, ts, model,"
                        " input, output, cache_read, cache_write_5m, cache_write_1h,"
                        " reasoning, is_subagent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (t.agent, t.turn_key, *row),
                    )
                    changed += 1
                elif cur[0] == t.source and tuple(cur[1:]) != row:
                    self.conn.execute(
                        "UPDATE turns SET session_id=?, source=?, ts=?, model=?, input=?,"
                        " output=?, cache_read=?, cache_write_5m=?, cache_write_1h=?,"
                        " reasoning=?, is_subagent=? WHERE agent=? AND turn_key=?",
                        (*row, t.agent, t.turn_key),
                    )
                    changed += 1
            for s in r.sessions:
                self.conn.execute(
                    "INSERT INTO sessions (agent, session_id, project, started)"
                    " VALUES (?,?,?,?) ON CONFLICT(agent, session_id) DO UPDATE SET"
                    " project=COALESCE(excluded.project, project),"
                    " started=CASE WHEN started IS NULL OR"
                    "  (excluded.started IS NOT NULL AND excluded.started < started)"
                    "  THEN excluded.started ELSE started END",
                    (s.agent, s.session_id, s.project, _iso(s.started)),
                )
            for c in r.cutoffs:
                self.conn.execute(
                    "INSERT OR IGNORE INTO cutoffs VALUES (?,?,?,?)",
                    (c.agent, c.session_id, _iso(c.ts), c.message),
                )
            for v in r.vendor_limits:
                self.conn.execute(
                    "INSERT OR IGNORE INTO vendor_limits VALUES (?,?,?,?,?)",
                    (v.agent, _iso(v.ts), v.window_minutes, v.used_percent, _iso(v.resets_at)),
                )
        return changed

    def get_cursor(self, source: str) -> tuple[int, int] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT offset, size FROM cursors WHERE source=?", (source,)
            ).fetchone()
        return (row[0], row[1]) if row else None

    def set_cursor(self, source: str, offset: int, size: int, note: str | None = None) -> None:
        """Record the parse position; `note` is the file's current data notice (None clears)."""
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO cursors (source, offset, size, note) VALUES (?,?,?,?)"
                " ON CONFLICT(source) DO UPDATE SET offset=excluded.offset,"
                " size=excluded.size, note=excluded.note",
                (source, offset, size, note),
            )

    def get_notes(self) -> dict[str, str]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT source, note FROM cursors WHERE note IS NOT NULL").fetchall()
        return dict(rows)

    def add_calibration(self, agent: Agent, window: str, ts: datetime, percent: float) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO calibrations VALUES (?,?,?,?)", (agent, window, _iso(ts), percent)
            )
