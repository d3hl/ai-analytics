from datetime import datetime, timezone

import pytest

from ai_analytics.models import Cutoff, ParseResult, SessionMeta, Turn, VendorLimit
from ai_analytics.store import Store

TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def turn(source="a.jsonl", output=10, cache_read=0, key="k1"):
    return Turn("claude", "s1", key, source, TS, "m", 1, output, cache_read, None, None, None)


def result(*turns):
    return ParseResult(list(turns), [], [], [], 0, [], frozenset())


def rows(store):
    return store.reader().execute("SELECT output, source FROM turns").fetchall()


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
    assert s.reader().execute("SELECT cache_read FROM turns").fetchone()[0] is None


def test_cursor_roundtrip(tmp_path):
    s = Store(tmp_path / "d.db")
    assert s.get_cursor("f") is None
    s.set_cursor("f", 120, 300)
    assert s.get_cursor("f") == (120, 300)


def full(sessions=(), cutoffs=(), limits=()):
    return ParseResult([], list(sessions), list(cutoffs), list(limits), 0, [], frozenset())


def test_session_merge_keeps_project_and_earliest_started(tmp_path):
    s = Store(tmp_path / "d.db")
    late, early = datetime(2026, 2, 1, tzinfo=timezone.utc), datetime(2026, 1, 1, tzinfo=timezone.utc)
    s.add(full(sessions=[SessionMeta("claude", "s1", "proj", late)]))
    s.add(full(sessions=[SessionMeta("claude", "s1", None, early)]))
    s.add(full(sessions=[SessionMeta("claude", "s1", None, late)]))
    rows = s.reader().execute("SELECT project, started FROM sessions").fetchall()
    assert rows == [("proj", early.isoformat())]


def test_cutoffs_dedupe(tmp_path):
    s = Store(tmp_path / "d.db")
    c = Cutoff("claude", "s1", TS, "limit hit")
    s.add(full(cutoffs=[c]))
    s.add(full(cutoffs=[c]))
    assert s.reader().execute("SELECT COUNT(*) FROM cutoffs").fetchone()[0] == 1


def test_vendor_limits_dedupe(tmp_path):
    s = Store(tmp_path / "d.db")
    v = VendorLimit("codex", TS, 300, 12.5, TS)
    s.add(full(limits=[v]))
    s.add(full(limits=[v]))
    s.add(full(limits=[VendorLimit("codex", TS, 10080, 3.0, TS)]))
    assert s.reader().execute("SELECT COUNT(*) FROM vendor_limits").fetchone()[0] == 2


def test_calibration_roundtrip(tmp_path):
    s = Store(tmp_path / "d.db")
    s.add_calibration("claude", "5h", TS, 42.0)
    assert s.reader().execute("SELECT agent, window, percent FROM calibrations").fetchall() == [
        ("claude", "5h", 42.0)
    ]


def test_reader_does_not_see_uncommitted_write(tmp_path):
    s = Store(tmp_path / "d.db")
    s.conn.execute(
        "INSERT INTO sessions (agent, session_id) VALUES ('claude', 'x')"
    )  # uncommitted
    assert s.reader().execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    s.conn.commit()
    assert s.reader().execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


def test_naive_datetime_rejected_and_parent_dir_created(tmp_path):
    s = Store(tmp_path / "sub" / "d.db")
    with pytest.raises(ValueError):
        s.add_calibration("claude", "5h", datetime(2026, 1, 1), 1.0)
