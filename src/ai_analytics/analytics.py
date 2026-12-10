"""Session, runaway, compare, project and plan-value analytics.

All valuation goes through pricing.turn_value. Reads use store.reader() only.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone

from .models import Agent, Turn
from .pricing import Price, turn_value
from .store import Store, _iso

MIN_PRICED_SESSIONS = 5

_COLS = ("agent, session_id, turn_key, source, ts, model, input, output, cache_read,"
         " cache_write_5m, cache_write_1h, reasoning, is_subagent")


@dataclass
class SessionRow:
    agent: Agent
    session_id: str
    project: str | None  # full path; use project_label() for display
    started: datetime  # first turn inside the queried range
    ended: datetime  # last turn inside the queried range
    tokens: int  # see _tokens
    value: float | None  # None only if ALL turns unpriced
    partial: bool  # any turn unpriced
    turns: int
    subagent_value: float


def project_label(path: str | None) -> str:
    if not path:
        return "unknown"
    return path.rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1] or "unknown"


def _tokens(t: Turn) -> int:
    """input + output + cache_read + cache_write_5m + cache_write_1h, None counted as 0.
    Reasoning is not added (already inside output)."""
    return sum(x or 0 for x in (t.input, t.output, t.cache_read, t.cache_write_5m,
                                t.cache_write_1h))


def _to_turn(r: tuple) -> Turn:
    return Turn(r[0], r[1], r[2], r[3], datetime.fromisoformat(r[4]), r[5], r[6], r[7],
                r[8], r[9], r[10], r[11], bool(r[12]))


def _fetch(store: Store, prices: dict[str, Price], where: str, params: list,
           ) -> list[tuple[Turn, float | None]]:
    conn = store.reader()
    try:
        cur = conn.execute(f"SELECT {_COLS} FROM turns WHERE {where} ORDER BY ts", params)
        out = []
        for r in cur:
            t = _to_turn(r)
            out.append((t, turn_value(t, prices)))
        return out
    finally:
        conn.close()


def turn_rows(store: Store, prices: dict[str, Price], since: datetime, until: datetime,
              agent: Agent | None = None) -> list[tuple[Turn, float | None]]:
    """Turns with ts in [since, until) paired with their value (None if unpriced)."""
    where, params = "ts >= ? AND ts < ?", [_iso(since), _iso(until)]
    if agent:
        where += " AND agent = ?"
        params.append(agent)
    return _fetch(store, prices, where, params)


def _sum(vals: list[float | None]) -> tuple[float | None, bool]:
    priced = [v for v in vals if v is not None]
    return (sum(priced) if priced else None), len(priced) < len(vals)


def session_rows(store: Store, prices: dict[str, Price], since: datetime, until: datetime,
                 agent: Agent | None = None, project: str | None = None) -> list[SessionRow]:
    pairs = turn_rows(store, prices, since, until, agent)
    conn = store.reader()
    try:
        projs = {(a, s): p for a, s, p in
                 conn.execute("SELECT agent, session_id, project FROM sessions")}
    finally:
        conn.close()
    groups: dict[tuple[str, str], list[tuple[Turn, float | None]]] = defaultdict(list)
    for t, v in pairs:
        groups[(t.agent, t.session_id)].append((t, v))
    rows = []
    for (a, sid), items in groups.items():
        proj = projs.get((a, sid))
        if project is not None and proj != project:
            continue
        value, partial = _sum([v for _, v in items])
        rows.append(SessionRow(
            a, sid, proj, min(t.ts for t, _ in items), max(t.ts for t, _ in items),
            sum(_tokens(t) for t, _ in items), value, partial, len(items),
            sum(v or 0.0 for t, v in items if t.is_subagent)))
    rows.sort(key=lambda r: r.started)
    return rows


def runaways(rows: list[SessionRow], multiplier: float) -> list[tuple[SessionRow, float]]:
    by_agent: dict[str, list[SessionRow]] = defaultdict(list)
    for r in rows:
        if r.value is not None:
            by_agent[r.agent].append(r)
    out = []
    for priced in by_agent.values():
        if len(priced) < MIN_PRICED_SESSIONS:
            continue
        med = statistics.median(r.value for r in priced)
        if med <= 0:
            continue
        for r in priced:
            ratio = r.value / med
            if ratio >= multiplier:
                out.append((r, ratio))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def agent_compare(rows: list[SessionRow]) -> dict[Agent, dict]:
    by_agent: dict[Agent, list[SessionRow]] = defaultdict(list)
    for r in rows:
        by_agent[r.agent].append(r)
    out = {}
    for a, rs in by_agent.items():
        priced = [r.value for r in rs if r.value is not None]
        daily: dict[date, float] = defaultdict(float)
        for r in rs:
            if r.value is not None:
                daily[r.started.astimezone(timezone.utc).date()] += r.value
        out[a] = {
            "median_value": statistics.median(priced) if priced else None,
            "sessions": len(rs),
            "daily": sorted(daily.items()),
            "partial": any(r.partial for r in rs),
        }
    return out


def projects(rows: list[SessionRow]) -> list[tuple[str, dict[Agent, float]]]:
    acc: dict[str, dict[Agent, float]] = defaultdict(lambda: defaultdict(float))
    for r in rows:
        if r.value is not None:
            acc[r.project or "unknown"][r.agent] += r.value
        else:
            acc[r.project or "unknown"]  # keep bucket visible
    res = [(p, dict(d)) for p, d in acc.items()]
    res.sort(key=lambda x: sum(x[1].values()), reverse=True)
    return res


def plan_value(store: Store, prices: dict[str, Price], month_start: date,
               plan_price: dict[Agent, float]) -> dict[Agent, dict]:
    start = datetime(month_start.year, month_start.month, 1, tzinfo=timezone.utc)
    end = (datetime(start.year + 1, 1, 1, tzinfo=timezone.utc) if start.month == 12
           else datetime(start.year, start.month + 1, 1, tzinfo=timezone.utc))
    pairs = turn_rows(store, prices, start, end)
    out = {}
    for a, price in plan_price.items():
        vals = [v for t, v in pairs if t.agent == a]
        value, partial = _sum(vals)
        out[a] = {"value": value, "price": price, "partial": partial, "turns": len(vals)}
    return out


def session_turns(store: Store, prices: dict[str, Price], agent: Agent,
                  session_id: str) -> list[dict]:
    pairs = _fetch(store, prices, "agent = ? AND session_id = ?", [agent, session_id])
    return [{"ts": t.ts, "tokens": _tokens(t), "value": v, "is_subagent": t.is_subagent}
            for t, v in pairs]
