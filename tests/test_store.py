from datetime import datetime, timezone

from ai_analytics.models import ParseResult, Turn
from ai_analytics.store import Store

TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def turn(source="a.jsonl", output=10, cache_read=0, key="k1"):
    return Turn("claude", "s1", key, source, TS, "m", 1, output, cache_read, None, None, None)


def result(*turns):
    return ParseResult(list(turns), [], [], [], 0, [], frozenset())


def rows(store):
    return store.conn.execute("SELECT output, source FROM turns").fetchall()


def test_same_source_rewrite_replaces(tmp_path):
    s = Store(tmp_path / "d.db")
    assert s.add(result(turn(output=10))) == 1
    assert s.add(result(turn(output=50))) == 1
    assert [r[0] for r in rows(s)] == [50]


def test_other_source_copy_ignored(tmp_path):
    s = Store(tmp_path / "d.db")
    s.add(result(turn(output=10)))
    assert s.add(result(turn(source="b.jsonl", output=99))) == 0
    assert rows(s) == [(10, "a.jsonl")]


def test_none_survives_roundtrip(tmp_path):
    s = Store(tmp_path / "d.db")
    s.add(result(turn(cache_read=None)))
    assert s.conn.execute("SELECT cache_read FROM turns").fetchone()[0] is None


def test_cursor_roundtrip(tmp_path):
    s = Store(tmp_path / "d.db")
    assert s.get_cursor("f") is None
    s.set_cursor("f", 120, 300)
    assert s.get_cursor("f") == (120, 300)
