from datetime import date, datetime, timedelta, timezone

from ai_analytics.analytics import (
    SessionRow, agent_compare, plan_value, project_label, projects, runaways,
    session_rows, session_turns, turn_rows,
)
from ai_analytics.models import ParseResult, SessionMeta, Turn
from ai_analytics.pricing import Price
from ai_analytics.store import Store

T0 = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
# $1 per token so value == output tokens
PRICES = {"m": Price(1e6, 1e6, 1e6, 1e6, 1e6)}


def mk(sid, key, ts=T0, output=10, model="m", sub=False, agent="claude"):
    return Turn(agent, sid, key, "f", ts, model, 0, output, 0, None, None, None, sub)


def build(tmp_path, turns, metas=()):
    s = Store(tmp_path / "d.db")
    s.add(ParseResult(list(turns), list(metas), [], [], 0, [], frozenset()))
    return s


def row(agent="claude", value=1.0, sid="x", project=None, partial=False):
    return SessionRow(agent, sid, project, T0, T0, 0, value, partial, 1, 0.0)


WIDE = (T0 - timedelta(days=400), T0 + timedelta(days=400))


def test_subagent_rollup(tmp_path):
    s = build(tmp_path, [mk("p", "a", output=10), mk("p", "b", output=5, sub=True)],
              [SessionMeta("claude", "p", "/h/proj", T0)])
    rows = session_rows(s, PRICES, *WIDE)
    assert len(rows) == 1
    r = rows[0]
    assert r.subagent_value == 5 and r.value == 15 and r.turns == 2
    assert r.project == "/h/proj" and r.tokens == 15 and not r.partial


def test_runaway_ratio():
    rows = [row(value=v, sid=str(i)) for i, v in enumerate([1, 1, 1, 1, 1, 4])]
    out = runaways(rows, 3.0)
    assert [(r.value, ratio) for r, ratio in out] == [(4, 4.0)]


def test_few_sessions_no_flags():
    rows = [row(value=v) for v in [1, 1, 1, 100]]
    assert runaways(rows, 3.0) == []


def test_unpriced_excluded_from_median():
    rows = [row(value=v) for v in [1, 1, 1, 1, 1, 4]] + [row(value=None) for _ in range(10)]
    out = runaways(rows, 3.0)
    assert len(out) == 1 and out[0][1] == 4.0


def test_all_unpriced_value_none_not_zero(tmp_path):
    s = build(tmp_path, [mk("p", "a", model="unknown"), mk("p", "b", model="unknown")])
    r = session_rows(s, PRICES, *WIDE)[0]
    assert r.value is None and r.partial


def test_partial_mixed(tmp_path):
    s = build(tmp_path, [mk("p", "a"), mk("p", "b", model="unknown")])
    r = session_rows(s, PRICES, *WIDE)[0]
    assert r.value == 10 and r.partial


def test_projects_unknown_bucket():
    rows = [row(value=2, project="/a/b"), row(value=1, project=None),
            row(agent="codex", value=3, project="/a/b")]
    out = projects(rows)
    assert out[0] == ("/a/b", {"claude": 2, "codex": 3})
    assert out[1] == ("unknown", {"claude": 1})
    assert project_label("/a/b/") == "b" and project_label(None) == "unknown"


def test_plan_value_month_bounds(tmp_path):
    turns = [
        mk("a", "1", ts=datetime(2026, 2, 28, 23, 59, tzinfo=timezone.utc), output=100),
        mk("a", "2", ts=datetime(2026, 3, 1, tzinfo=timezone.utc), output=10),
        mk("a", "3", ts=datetime(2026, 3, 31, 23, 59, tzinfo=timezone.utc), output=1),
        mk("a", "4", ts=datetime(2026, 4, 1, tzinfo=timezone.utc), output=1000),
    ]
    s = build(tmp_path, turns)
    pv = plan_value(s, PRICES, date(2026, 3, 1), {"claude": 20, "codex": 20, "antigravity": 20})
    assert pv["claude"] == {"value": 11, "price": 20, "partial": False, "turns": 2}
    assert pv["codex"]["value"] is None and pv["codex"]["turns"] == 0


def test_range_filter_and_sums(tmp_path):
    s = build(tmp_path, [mk("p", "a", ts=T0, output=10),
                         mk("p", "b", ts=T0 + timedelta(days=5), output=7)])
    r = session_rows(s, PRICES, T0, T0 + timedelta(days=1))
    assert len(r) == 1 and r[0].value == 10
    assert session_rows(s, PRICES, T0, T0 + timedelta(days=1), agent="codex") == []
    assert len(turn_rows(s, PRICES, T0, T0 + timedelta(days=1))) == 1


def test_agent_compare_and_turns(tmp_path):
    s = build(tmp_path, [mk("p", "a", output=10), mk("q", "b", output=30)])
    rows = session_rows(s, PRICES, *WIDE)
    c = agent_compare(rows)["claude"]
    assert c["median_value"] == 20 and c["sessions"] == 2
    assert c["daily"] == [(date(2026, 3, 1), 40)] and not c["partial"]
    st = session_turns(s, PRICES, "claude", "p")
    assert len(st) == 1 and st[0]["value"] == 10 and st[0]["tokens"] == 10
