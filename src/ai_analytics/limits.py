"""Usage-limit windows, learned ceilings and calibration.

Usage is measured in API value (USD at list prices); all valuation goes through
analytics.turn_rows. Reads use store.reader() only.

Rulings:
- A sample's window value is the API value of that agent's turns inside the window
  containing the sample timestamp, counted up to and including that timestamp.
  Unpriced turns contribute nothing; a window with no priced turns yields no sample.
- "5h" windows: fixed-start rule (the window opens at the first turn after the previous
  window ended) or, for vendor-rule agents (Codex), the VendorLimit row's own
  start = resets_at - window_minutes. "week": rolling 7 days ending at the timestamp,
  or the vendor window. Vendor-rule agents fall back to fixed/rolling when no vendor
  row covers a sample timestamp.
- Cutoffs feed the ceiling of their window. Codex cutoff messages read
  "{N}-minute window reached ..."; N picks the window (300 -> "5h", 10080 -> "week").
  Codex messages without a window ("hit your usage limit") and all Claude/Antigravity
  cutoffs count for "5h". A Codex cutoff whose window already has a vendor sample
  (same reset period) is the same event and adds no second sample.
- Fixed-start walks restart at the first turn after any gap >= the window length (a true
  boundary; the plain walk does this inherently). If there is no such gap in the 8-day
  lookback, the walk starts at the first lookback turn, which is an approximation
  (phase may be shifted).
- Codex vendor-derived samples: at most one per (window_minutes, resets_at), the latest
  reading with used_percent >= 5.
- Nothing is clamped: usage above 100 % is shown as-is.
"""
from __future__ import annotations

import re
import statistics
import tomllib
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from .analytics import turn_rows
from .models import Agent
from .pricing import Price
from .store import Store

AGENTS: tuple[Agent, ...] = ("claude", "codex", "antigravity")
WINDOWS = ("5h", "week")
LENGTH = {"5h": timedelta(hours=5), "week": timedelta(days=7)}
MINUTES = {"5h": 300, "week": 10080}
LOOKBACK = timedelta(days=8)
MIN_VENDOR_PERCENT = 5.0
DEFAULT_RULES_PATH = Path(__file__).resolve().parents[2] / "limits.toml"
_DEFAULT_RULES = {"five_hour": "fixed_start", "week": "rolling", "confirmed": False}


@dataclass
class Ceiling:
    value: float | None
    n_readings: int
    n_cutoffs: int
    tentative: bool
    partial: bool = False  # some sample's window had unpriced usage


@dataclass
class LimitCard:
    agent: Agent
    window: Literal["5h", "week"]
    start: datetime | None
    resets_at: datetime | None
    used_value: float | None  # None: the window has turns but none are priced
    used_percent: float | None
    percent_source: Literal["vendor", "ceiling", None]
    ceiling: Ceiling
    rule_confirmed: bool
    used_partial: bool = False  # some turns in the window are unpriced and not counted in used


def load_rules(path: Path | None = None) -> dict[str, dict]:
    p = Path(path) if path else DEFAULT_RULES_PATH
    if not p.exists():
        return {}
    return tomllib.loads(p.read_text())


def fixed_start_window(turn_times: list[datetime], length: timedelta, now: datetime,
                       ) -> tuple[datetime, datetime] | None:
    if not turn_times:
        return None
    times = sorted(turn_times)
    start = times[0]
    for t in times:
        if t >= start + length:
            start = t
    return (start, start + length) if now < start + length else None


def ceiling_from(samples_readings: list[float], samples_cutoffs: list[float],
                 partial: bool = False) -> Ceiling:
    allv = list(samples_readings) + list(samples_cutoffs)
    n = len(allv)
    return Ceiling(statistics.median(allv) if allv else None,
                   len(samples_readings), len(samples_cutoffs), n < 2, partial and n > 0)


# A sample is skipped when unpriced turns exceed this share of the window's tokens.
UNPRICED_TOKEN_SHARE_MAX = 0.10


class _Turns:
    """In-memory turns of one agent: ts-sorted, each with value (None if unpriced)."""

    def __init__(self, pairs):
        self.ts = [t.ts for t, _ in pairs]
        self.vals = [v for _, v in pairs]
        self.toks = [(t.input or 0) + (t.output or 0) + (t.cache_read or 0)
                     + (t.cache_write_5m or 0) + (t.cache_write_1h or 0) for t, _ in pairs]

    def times(self, lo: datetime, hi: datetime) -> list[datetime]:
        return self.ts[bisect_left(self.ts, lo):bisect_right(self.ts, hi)]

    def unpriced_share(self, lo: datetime, hi: datetime) -> float:
        """Share of the window's tokens in unpriced turns (turn share if no tokens)."""
        i, j = bisect_left(self.ts, lo), bisect_right(self.ts, hi)
        vals, toks = self.vals[i:j], self.toks[i:j]
        total = sum(toks)
        if total:
            return sum(t for v, t in zip(vals, toks) if v is None) / total
        return sum(v is None for v in vals) / len(vals) if vals else 0.0

    def value(self, lo: datetime, hi: datetime) -> float | None:
        """Sum of priced turns with lo <= ts <= hi; None if there are none."""
        vs = [v for v in self.vals[bisect_left(self.ts, lo):bisect_right(self.ts, hi)]
              if v is not None]
        return sum(vs) if vs else None


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _merge(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for lo, hi in sorted(intervals):
        if out and lo <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def limit_cards(store: Store, prices: dict[str, Price], now: datetime,
                rules: dict[str, dict] | None = None) -> list[LimitCard]:
    rules = load_rules() if rules is None else rules
    conn = store.reader()
    try:
        calibs = conn.execute("SELECT agent, window, ts, percent FROM calibrations").fetchall()
        cuts = conn.execute("SELECT agent, ts, message FROM cutoffs").fetchall()
        # latest reading >= 5 % per (agent, window, resets_at)
        # SQLite bare-column rule: used_percent comes from the row holding MAX(ts)
        vsamples = conn.execute(
            "SELECT agent, MAX(ts), window_minutes, used_percent, resets_at FROM vendor_limits"
            " WHERE used_percent >= ? GROUP BY agent, window_minutes, resets_at",
            (MIN_VENDOR_PERCENT,)).fetchall()
        vwindows = conn.execute(
            "SELECT DISTINCT agent, window_minutes, resets_at FROM vendor_limits").fetchall()
        vlatest = {}
        for a, m in {(a, m) for a, m, _ in vwindows}:
            vlatest[(a, m)] = conn.execute(
                "SELECT used_percent, resets_at FROM vendor_limits"
                " WHERE agent=? AND window_minutes=? ORDER BY ts DESC LIMIT 1",
                (a, m)).fetchone()
    finally:
        conn.close()

    vwin: dict[tuple[str, int], list[tuple[datetime, datetime]]] = {}
    for a, m, r in vwindows:
        end = _dt(r)
        vwin.setdefault((a, m), []).append((end - timedelta(minutes=m), end))

    # (agent, window, ts, kind, payload): kind "pct" -> value/percent*100, "cut" -> value
    raw: list[tuple[str, str, datetime, str, float | None, tuple | None]] = []
    for a, w, ts, pct in calibs:
        if w in LENGTH and pct and pct > 0:
            raw.append((a, w, _dt(ts), "pct", pct, None))
    covered = [(a, {300: "5h", 10080: "week"}.get(m), _dt(r) - timedelta(minutes=m), _dt(r))
               for a, _, m, _, r in vsamples]
    for a, ts, msg in cuts:
        w, t = "5h", _dt(ts)
        if a == "codex":
            m = re.search(r"(\d+)-minute window", msg)
            if m:
                w = {300: "5h", 10080: "week"}.get(int(m.group(1)))
                if w is None:
                    continue
            if any(ca == a and cw == w and s <= t < e for ca, cw, s, e in covered):
                continue  # same event as a vendor sample
        raw.append((a, w, t, "cut", None, None))
    for a, ts, m, pct, r in vsamples:
        w = {300: "5h", 10080: "week"}.get(m)
        if w:
            end = _dt(r)
            raw.append((a, w, _dt(ts), "pct", pct, (end - timedelta(minutes=m), end)))

    turns: dict[str, _Turns] = {}
    for a in AGENTS:
        iv = [(now - LOOKBACK, now)]
        iv += [(ts - LOOKBACK, ts) for ag, _, ts, _, _, _ in raw if ag == a]
        pairs = []
        for lo, hi in _merge(iv):
            pairs += turn_rows(store, prices, lo, hi + timedelta(microseconds=1), a)
        pairs.sort(key=lambda p: p[0].ts)
        seen, uniq = set(), []
        for t, v in pairs:
            if t.turn_key not in seen:
                seen.add(t.turn_key)
                uniq.append((t, v))
        turns[a] = _Turns(uniq)

    def rule(agent: str, window: str) -> str:
        r = {**_DEFAULT_RULES, **rules.get(agent, {})}
        return r["five_hour"] if window == "5h" else r["week"]

    def window_at(agent: str, window: str, ts: datetime, hint=None):
        """(start, end) of the window containing ts, or None."""
        if hint is not None:
            return hint
        if rule(agent, window) == "vendor":
            for s, e in vwin.get((agent, MINUTES[window]), []):
                if s <= ts < e:
                    return s, e
        if window == "week":
            return ts - LENGTH[window], ts
        return fixed_start_window(
            turns[agent].times(ts - LOOKBACK, ts), LENGTH[window], ts)

    readings: dict[tuple[str, str], list[float]] = {}
    cutoffs: dict[tuple[str, str], list[float]] = {}
    partial: set[tuple[str, str]] = set()
    for a, w, ts, kind, pct, hint in raw:
        win = window_at(a, w, ts, hint)
        if win is None:
            continue
        share = turns[a].unpriced_share(win[0], ts)
        if share > UNPRICED_TOKEN_SHARE_MAX:
            continue  # too little of the window is priced to yield a dollar ceiling
        if share > 0:
            partial.add((a, w))
        v = turns[a].value(win[0], ts)
        if v is None:
            continue
        if kind == "cut":
            cutoffs.setdefault((a, w), []).append(v)
        else:
            readings.setdefault((a, w), []).append(v / pct * 100)

    cards = []
    for a in AGENTS:
        confirmed = bool(rules.get(a, {}).get("confirmed", _DEFAULT_RULES["confirmed"]))
        for w in WINDOWS:
            ceil = ceiling_from(readings.get((a, w), []), cutoffs.get((a, w), []), (a, w) in partial)
            start = end = None
            vendor_pct = None
            if rule(a, w) == "vendor":
                latest = vlatest.get((a, MINUTES[w]))
                if latest:
                    e = _dt(latest[1])
                    if e > now:
                        start, end = e - timedelta(minutes=MINUTES[w]), e
                    vendor_pct = latest[0] if e > now else 0.0
            elif w == "week":
                start = now - LENGTH[w]
            else:
                win = fixed_start_window(
                    turns[a].times(now - LOOKBACK, now), LENGTH[w], now)
                if win:
                    start, end = win
            used: float | None = 0.0
            used_partial = False
            if start:
                used_partial = turns[a].unpriced_share(start, now) > 0
                used = turns[a].value(start, now)
                if used is None and not turns[a].times(start, now):
                    used = 0.0  # genuinely no turns; unpriced turns stay None
            if vendor_pct is not None:
                pct, src = vendor_pct, "vendor"
            elif ceil.value and used is not None:
                pct, src = used / ceil.value * 100, "ceiling"
            else:
                pct, src = None, None
            cards.append(LimitCard(a, w, start, end, used, pct, src, ceil, confirmed, used_partial))
    return cards
