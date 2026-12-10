import shutil
import threading
import time
from pathlib import Path

import zstandard

from ai_analytics.ingest import Ingestor
from ai_analytics.store import Store
from ai_analytics.watcher import start_watcher

FIX = Path(__file__).parent / "fixtures"


def line(rid: str, ts: str = "2026-01-01T00:00:00Z") -> str:
    return (
        f'{{"type":"assistant","sessionId":"s","requestId":"{rid}","timestamp":"{ts}",'
        f'"message":{{"id":"m{rid}","model":"x","usage":{{"input_tokens":1,"output_tokens":2,'
        f'"cache_read_input_tokens":3,"cache_creation_input_tokens":9}}}}}}\n'
    )


def count(store, agent=None):
    c = store.reader()
    try:
        q, a = "SELECT count(*) FROM turns", ()
        if agent:
            q, a = q + " WHERE agent=?", (agent,)
        return c.execute(q, a).fetchone()[0]
    finally:
        c.close()


def setup_claude(tmp_path):
    root = tmp_path / "claude"
    shutil.copytree(FIX / "claude", root)
    store = Store(tmp_path / "t.db")
    return root, store, Ingestor(store, {"claude": root})


def test_initial_scan_counts(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    assert ing.scan() == {"claude"}
    n = count(store, "claude")
    assert n > 0
    assert ing.scan() == set()
    assert count(store, "claude") == n
    assert ing.status["claude"].fields and ing.status["claude"].last_seen


def test_append_is_incremental(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    ing.scan()
    f = next(root.glob("*/*.jsonl"))
    with open(f, "a") as fh:
        fh.write(line("new1"))
    assert ing.ingest_file("claude", f) == 1


def test_partial_line_then_completed(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    ing.scan()
    f = next(root.glob("*/*.jsonl"))
    full = line("half")
    with open(f, "a") as fh:
        fh.write(full[:40])
    assert ing.ingest_file("claude", f) == 0
    with open(f, "a") as fh:
        fh.write(full[40:])
    assert ing.ingest_file("claude", f) == 1


def test_jsonl_replaced_by_zst_no_double(tmp_path):
    root = tmp_path / "codex"
    d = root / "2026" / "01" / "01"
    d.mkdir(parents=True)
    src = FIX / "codex" / "rollout-x.jsonl"
    j = d / "rollout-x.jsonl"
    shutil.copy(src, j)
    store = Store(tmp_path / "t.db")
    ing = Ingestor(store, {"codex": root})
    ing.scan()
    n = count(store)
    assert n == 2
    j.unlink()
    (d / "rollout-x.jsonl.zst").write_bytes(zstandard.ZstdCompressor().compress(src.read_bytes()))
    ing.scan()
    assert count(store) == n
    z = d / "rollout-x.jsonl.zst"
    assert store.get_cursor(str(z))[0] == -1
    assert ing.ingest_file("codex", z) == 0


def test_truncated_file_resets_cursor(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    ing.scan()
    n = count(store)
    f = next(root.glob("*/*.jsonl"))
    f.write_text(line("a"))
    ing.scan()
    assert count(store) == n + 1  # no duplicates of earlier turns
    assert ing.scan() == set()


def test_newest_first(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    old = root / "p" / "old.jsonl"
    new = root / "p" / "new.jsonl"
    old.parent.mkdir()
    old.write_text(line("o"))
    new.write_text(line("n"))
    import os
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    # only look at these two files: isolate root
    (root / "-home-user-proj").rename(tmp_path / "away")
    seen = []
    orig = ing._ingest_file
    ing._ingest_file = lambda a, p: (seen.append(p.name), orig(a, p))[1]
    ing.scan()
    assert seen == ["new.jsonl", "old.jsonl"]


def test_parser_exception_isolated(tmp_path):
    root = tmp_path / "codex"
    d = root / "2026" / "01" / "01"
    d.mkdir(parents=True)
    bad = d / "rollout-bad.jsonl.zst"
    bad.write_bytes(b"not zstd at all")
    shutil.copy(FIX / "codex" / "rollout-x.jsonl", d / "rollout-x.jsonl")
    store = Store(tmp_path / "t.db")
    ing = Ingestor(store, {"codex": root})
    ing.scan()
    st = ing.status["codex"]
    assert st.state == "error" and st.last_error and "Error" in st.last_error
    assert store.get_cursor(str(bad)) is None
    assert count(store) == 2
    bad.unlink()
    ing.scan()
    assert ing.status["codex"].state in ("live", "idle")


def test_missing_root_and_no_parser(tmp_path):
    store = Store(tmp_path / "t.db")
    ing = Ingestor(store, {"claude": tmp_path / "nope", "antigravity": tmp_path})
    assert ing.scan() == set()


def test_watcher_stops_cleanly(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    got = []
    before = threading.active_count()
    stop = start_watcher(ing, got.append, debounce=0.2, fallback=30)
    time.sleep(0.3)
    f = next(root.glob("*/*.jsonl"))
    with open(f, "a") as fh:
        fh.write(line("w1"))
    deadline = time.time() + 5
    while not got and time.time() < deadline:
        time.sleep(0.1)
    stop()
    assert got and got[0] == {"claude"}
    time.sleep(0.2)
    assert threading.active_count() <= before


def test_all_malformed_lines_is_error(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    f = root / "p" / "bad.jsonl"
    f.parent.mkdir()
    f.write_text("garbage one\ngarbage two\n")
    ing.scan()
    st = ing.status["claude"]
    assert st.state == "error" and st.last_error and "garbage" not in st.last_error
    f.unlink()
    ing.scan()
    assert ing.status["claude"].state != "error"


def test_some_bad_lines_keeps_state_records_error(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    f = root / "p" / "mix.jsonl"
    f.parent.mkdir()
    f.write_text("garbage\n" + line("m1"))
    ing.scan()
    st = ing.status["claude"]
    assert st.state != "error" and st.last_error and st.error_count == 1


def test_non_matching_file_ignored(tmp_path):
    root, store, ing = setup_claude(tmp_path)
    junk = root / "-home-user-proj" / "notes.md"
    junk.write_text(line("x"))
    tmp = root / "-home-user-proj" / "x.jsonl.tmp"
    tmp.write_text(line("y"))
    deep = root / "-home-user-proj" / "a" / "b" / "tool-results" / "z.jsonl"
    deep.parent.mkdir(parents=True)
    deep.write_text(line("z"))
    for p in (junk, tmp, deep):
        assert ing.ingest_file("claude", p) == 0
        assert store.get_cursor(str(p)) is None
    queued = []
    got = []
    stop = start_watcher(ing, got.append, debounce=0.2, fallback=30)
    time.sleep(0.3)
    junk.write_text(line("x2"))
    time.sleep(0.8)
    stop()
    assert got == [] and store.get_cursor(str(junk)) is None


def test_shrink_below_size_at_read_resets(tmp_path):
    root = tmp_path / "claude"
    f = root / "p" / "s.jsonl"
    f.parent.mkdir(parents=True)
    store = Store(tmp_path / "t.db")
    ing = Ingestor(store, {"claude": root})
    f.write_text(line("a") + line("b") + line("c") + line("d")[:200])  # trailing partial
    ing.scan()
    cur, size = store.get_cursor(str(f))
    assert cur < size
    new = line("e") + line("f") + line("g") + line("h")[:100]  # shorter than size, longer than cursor
    assert cur < len(new) < size
    f.write_text(new)
    ing.scan()
    assert count(store) == 6  # a,b,c + e,f,g (reparsed from 0)
