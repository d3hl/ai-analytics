import pytest
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from ai_analytics.ingest import Ingestor
from ai_analytics.parsers import antigravity
from ai_analytics.store import Store

CONV = "3bc58f92-1111-2222-3333-444455556666"


# --- minimal protobuf encoder (tests only) ---------------------------------
def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def f_int(field: int, v: int) -> bytes:
    return varint(field << 3) + varint(v)


def f_len(field: int, b) -> bytes:
    if isinstance(b, str):
        b = b.encode()
    return varint(field << 3 | 2) + varint(len(b)) + b


def ts_msg(secs: int, nanos: int = 0) -> bytes:
    return f_int(1, secs) + f_int(2, nanos)


def gen_blob(*, inp=100, cache=None, out=20, think=None, model="gemini-4-neon", enum=1537,
             rid="req_1", last_step=0, with_model=True, kv_enum=None) -> bytes:
    u = b""
    if enum is not None:
        u += f_int(1, enum)
    if inp is not None:
        u += f_int(2, inp)
    if out is not None:
        u += f_int(3, out)
    if cache is not None:
        u += f_int(5, cache)
    u += f_int(6, 24)
    if rid is not None:
        u += f_len(7, rid)
    if think is not None:
        u += f_int(10, think)
    m = f_len(4, u)
    if with_model:
        m += f_len(19, model)
    kvs = [("last_step_index", str(last_step))]
    if kv_enum is not None:
        kvs.append(("model_enum", f"MODEL_PLACEHOLDER_M{kv_enum}"))
    for k, v in kvs:
        m += f_len(20, f_len(1, k) + f_len(2, v))
    m += f_len(8, b"x" * 5000)  # fake large system prompt, must be ignored
    return f_len(1, m)


def step_meta(rid: str, secs: int) -> bytes:
    return f_len(1, ts_msg(secs, 5)) + f_len(9, f_len(7, rid))


def make_db(path: Path, gens, steps=(), workspaces=("file:///home/u/proj",), start=1796760000,
            wal=False):
    c = sqlite3.connect(path)
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.executescript(
        "CREATE TABLE steps (idx integer, step_type integer NOT NULL DEFAULT 0,"
        " status integer NOT NULL DEFAULT 0, has_subtrajectory numeric NOT NULL DEFAULT false,"
        " metadata blob, error_details blob, permissions blob, task_details blob,"
        " render_info blob, step_payload blob, step_format integer NOT NULL DEFAULT 0,"
        " PRIMARY KEY (idx));"
        "CREATE TABLE gen_metadata (idx integer, data blob, size integer NOT NULL DEFAULT 0,"
        " PRIMARY KEY (idx));"
        "CREATE TABLE trajectory_metadata_blob (id text DEFAULT 'main', data blob,"
        " PRIMARY KEY (id));"
    )
    for idx, blob in gens:
        c.execute("INSERT INTO gen_metadata (idx, data) VALUES (?,?)", (idx, blob))
    for idx, typ, meta in steps:
        c.execute("INSERT INTO steps (idx, step_type, metadata) VALUES (?,?,?)", (idx, typ, meta))
    tm = f_len(2, ts_msg(start)) + b"".join(f_len(7, w) for w in workspaces)
    c.execute("INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)", (tm,))
    c.commit()
    c.close()


def basic(tmp_path, **kw) -> Path:
    p = tmp_path / f"{CONV}.db"
    gens = [
        (0, gen_blob(inp=23378, cache=None, out=100, think=60, rid="r0", last_step=0)),
        (1, gen_blob(inp=2978, cache=21435, out=50, rid="r1", last_step=2)),
    ]
    steps = [(1, 15, step_meta("r0", 1796760451)), (3, 15, step_meta("r1", 1796760500))]
    make_db(p, gens, steps, **kw)
    return p


def test_parse_full_fields(tmp_path):
    r = antigravity.parse(basic(tmp_path), 0)
    assert r.errors == []
    assert len(r.turns) == 2
    t0, t1 = r.turns
    assert t0.turn_key == f"{CONV}:0" and t0.session_id == CONV and t0.agent == "antigravity"
    assert (t0.input, t0.cache_read, t0.output, t0.reasoning) == (23378, 0, 100, 60)
    assert (t0.cache_write_5m, t0.cache_write_1h) == (None, None)
    assert t0.model == "gemini-4-neon"
    assert t0.ts == datetime.fromtimestamp(1796760451, timezone.utc)
    assert t0.ts.tzinfo is not None and t0.ts.utcoffset().total_seconds() == 0
    assert (t1.input, t1.cache_read, t1.output, t1.reasoning) == (2978, 21435, 50, None)
    assert r.fields_provided == frozenset({"input", "output", "cache_read", "reasoning"})
    assert r.sessions[0].session_id == CONV
    assert r.sessions[0].project == "/home/u/proj"
    assert r.sessions[0].started == datetime.fromtimestamp(1796760000, timezone.utc)
    assert r.new_cursor == 2


def test_cursor_skips_old_steps(tmp_path):
    p = basic(tmp_path)
    r = antigravity.parse(p, 0)
    r2 = antigravity.parse(p, r.new_cursor)
    assert r2.turns == [] and r2.new_cursor == r.new_cursor
    r3 = antigravity.parse(p, 1)
    assert [t.turn_key for t in r3.turns] == [f"{CONV}:1"]


def test_workspace_skips_tmp_and_decodes(tmp_path):
    p = basic(tmp_path, workspaces=("file:///tmp/x/cwd", "file:///home/u/my%20proj"))
    assert antigravity.parse(p, 0).sessions[0].project == "/home/u/my proj"
    p2 = tmp_path / "other.db"
    make_db(p2, [], workspaces=("file:///tmp/x/cwd",))
    assert antigravity.parse(p2, 0).sessions[0].project == "/tmp/x/cwd"


def test_model_enum_fallback(tmp_path):
    p = tmp_path / f"{CONV}.db"
    gens = [
        (0, gen_blob(rid="a", last_step=0, model="gemini-x", enum=537)),
        (1, gen_blob(rid="b", last_step=2, with_model=False, enum=537)),
        (2, gen_blob(rid="c", last_step=4, with_model=False, enum=None, kv_enum=537)),
        (3, gen_blob(rid="d", last_step=6, with_model=False, enum=999)),
    ]
    steps = [(i * 2 + 1, 15, step_meta(r, 1796760000 + i)) for i, r in enumerate("abcd")]
    make_db(p, gens, steps)
    r = antigravity.parse(p, 0)
    assert [t.model for t in r.turns] == ["gemini-x", "gemini-x", "gemini-x", None]


def test_timestamp_fallback_by_step_index(tmp_path):
    p = tmp_path / f"{CONV}.db"
    # response id does not match, but planner step at last_step_index+1 exists
    make_db(p, [(0, gen_blob(rid="zzz", last_step=4))], [(5, 15, step_meta("other", 1796760123))])
    r = antigravity.parse(p, 0)
    assert r.turns[0].ts == datetime.fromtimestamp(1796760123, timezone.utc)


def test_unresolved_timestamp_is_deferred_then_emitted(tmp_path):
    p = tmp_path / f"{CONV}.db"
    gens = [(0, gen_blob(rid="a", last_step=0)), (1, gen_blob(rid="b", last_step=2))]
    make_db(p, gens, [(1, 15, step_meta("a", 1796760000))])
    r = antigravity.parse(p, 0)
    assert [t.turn_key for t in r.turns] == [f"{CONV}:0"]
    assert r.new_cursor == 1  # does not advance past the in-flight generation
    c = sqlite3.connect(p)
    c.execute("INSERT INTO steps (idx, step_type, metadata) VALUES (3, 15, ?)",
              (step_meta("b", 1796760900),))
    c.commit()
    c.close()
    r2 = antigravity.parse(p, r.new_cursor)
    assert [t.turn_key for t in r2.turns] == [f"{CONV}:1"]
    assert r2.new_cursor == 2


def test_aborted_generation_does_not_block_forever(tmp_path):
    p = tmp_path / f"{CONV}.db"
    gens = [(0, gen_blob(rid="a", last_step=0)), (1, gen_blob(rid="b", last_step=2)),
            (2, gen_blob(rid="c", last_step=4))]
    steps = [(1, 15, step_meta("a", 1796760002)), (2, 132, step_meta("none", 1796760005)),
             (5, 15, step_meta("c", 1796760009))]
    make_db(p, gens, steps)
    r = antigravity.parse(p, 0)
    assert len(r.turns) == 3 and r.new_cursor == 3
    assert r.turns[1].ts == datetime.fromtimestamp(1796760005, timezone.utc)


def test_absent_input_means_all_none(tmp_path):
    p = tmp_path / f"{CONV}.db"
    make_db(p, [(0, gen_blob(inp=None, out=7, rid="a", last_step=0))],
            [(1, 15, step_meta("a", 1796760000))])
    t = antigravity.parse(p, 0).turns[0]
    assert (t.input, t.output, t.cache_read, t.reasoning) == (None, None, None, None)


def test_malformed_rows_skipped_content_free(tmp_path):
    p = tmp_path / f"{CONV}.db"
    secret = b"SECRET-CONTENT"
    gens = [
        (0, gen_blob(rid="a", last_step=0)),
        (1, f_len(1, b"\x22\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01" + secret)),  # bad varint
        (2, f_len(1, f_int(5, 1))[:-1]),  # truncated
        (3, f_len(1, varint(7 << 3 | 3) + secret)),  # group wire type
        (4, b""),
        (5, None),
        (6, gen_blob(rid="g", last_step=10)),
    ]
    steps = [(1, 15, step_meta("a", 1796760000)), (11, 15, step_meta("g", 1796760100))]
    make_db(p, gens, steps)
    r = antigravity.parse(p, 0)
    assert [t.turn_key for t in r.turns] == [f"{CONV}:0", f"{CONV}:6"]
    assert len(r.errors) == 5
    assert all("SECRET" not in e for e in r.errors)
    assert r.new_cursor == 7


def test_not_a_database(tmp_path):
    p = tmp_path / f"{CONV}.db"
    p.write_bytes(b"this is not sqlite" * 100)
    r = antigravity.parse(p, 3)
    assert r.errors and r.new_cursor == 3 and r.turns == []


def test_locked_db_retries(tmp_path):
    p = basic(tmp_path)
    holder = sqlite3.connect(p, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    r = antigravity.parse(p, 0)
    assert r.errors and r.new_cursor == 0 and r.turns == []
    holder.execute("ROLLBACK")
    holder.close()
    r2 = antigravity.parse(p, 0)
    assert r2.errors == [] and len(r2.turns) == 2


def snapshot(d: Path):
    return {
        f.name: (f.read_bytes(), f.stat().st_mtime_ns) for f in sorted(d.iterdir())
    }


def test_source_unmodified(tmp_path):
    p = basic(tmp_path)
    before = snapshot(tmp_path)
    assert antigravity.parse(p, 0).turns
    assert snapshot(tmp_path) == before
    assert sorted(os.listdir(tmp_path)) == sorted(before)


def test_source_unmodified_wal_db(tmp_path):
    # WAL-mode db with a leftover -wal and no -shm: opening it naively would create -shm
    src = tmp_path / "src"
    src.mkdir()
    p = basic(src, wal=True)
    keep = sqlite3.connect(p)
    keep.execute("PRAGMA wal_autocheckpoint=0")
    keep.execute("INSERT INTO gen_metadata (idx, data) VALUES (2, ?)",
                 (gen_blob(rid="w", last_step=6),))
    keep.execute("INSERT INTO steps (idx, step_type, metadata) VALUES (7, 15, ?)",
                 (step_meta("w", 1796760900),))
    keep.commit()
    # simulate crashed writer: copy db+wal away, drop -shm
    d = tmp_path / "frozen"
    d.mkdir()
    shutil.copy(p, d / p.name)
    shutil.copy(str(p) + "-wal", d / (p.name + "-wal"))
    keep.close()
    assert not (d / (p.name + "-shm")).exists()
    before = snapshot(d)
    r = antigravity.parse(d / p.name, 0)
    assert r.errors == [] and len(r.turns) == 3  # includes the row only in the -wal
    assert snapshot(d) == before


def test_source_unmodified_wal_db_clean(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    p = basic(src, wal=True)
    for suf in ("-wal", "-shm"):
        Path(str(p) + suf).unlink(missing_ok=True)
    before = snapshot(src)
    assert len(antigravity.parse(p, 0).turns) == 2
    assert snapshot(src) == before


# --- quota log ---------------------------------------------------------------
LOG = (
    "I1206 15:02:20.000001     562 server.go:1] hello\n"
    "E1206 15:02:26.012694     562 errorreport.go:282] agent executor error: generating and "
    "executing: transport error (ResourceExhausted, HTTP 429): Individual quota reached. "
    "Resets in 58m8s.: RESOURCE_EXHAUSTED (code 429): secret detail\n"
    "E1206 15:02:26.016750     562 errorreport.go:282] generating and executing: transport "
    "error (ResourceExhausted, HTTP 429): Individual quota reached. Resets in 58m8s.\n"
    "W1209 03:02:25.500000     600 classifier.go:334] autorun: x (ResourceExhausted, HTTP 429): y\n"
)


def test_quota_log(tmp_path):
    p = tmp_path / "acp-server-1.log"
    p.write_text(LOG)
    os.utime(p, (1796900000, 1796900000))  # 2026-12-10
    r = antigravity.parse_quota_log(p, 0)
    assert r.errors == []
    assert len(r.cutoffs) == 2  # the two same-second lines collapse
    c = r.cutoffs[0]
    assert c.agent == "antigravity" and c.session_id == ""
    assert c.message == "HTTP 429 ResourceExhausted"
    assert c.ts.tzinfo is not None and c.ts.utcoffset().total_seconds() == 0
    expect = datetime(2026, 12, 6, 15, 2, 26).astimezone().astimezone(timezone.utc)
    assert c.ts == expect
    assert r.new_cursor == len(LOG.encode())
    assert r.fields_provided == frozenset()
    assert r.turns == [] and r.sessions == []
    assert antigravity.parse_quota_log(p, r.new_cursor).cutoffs == []


def test_quota_log_partial_line_waits(tmp_path):
    p = tmp_path / "a.log"
    first = LOG.splitlines(keepends=True)[1]
    p.write_text(first + "E1207 01:00:00.1 x (ResourceExhausted, HTTP 429")
    r = antigravity.parse_quota_log(p, 0)
    assert len(r.cutoffs) == 1 and r.new_cursor == len(first.encode())


# --- ingestor wiring -----------------------------------------------------------
def test_ingestor_wiring(tmp_path):
    cli = tmp_path / "antigravity-cli"
    conv = cli / "conversations"
    log = cli / "log"
    conv.mkdir(parents=True)
    log.mkdir()
    basic(conv)
    (log / "acp-server-1.log").write_text(LOG)
    store = Store(tmp_path / "t.db")
    ing = Ingestor(store, {"antigravity": conv})
    assert ing.scan() == {"antigravity"}
    c = store.reader()
    try:
        assert c.execute("SELECT count(*) FROM turns").fetchone()[0] == 2
        assert c.execute("SELECT count(*) FROM cutoffs").fetchone()[0] == 2
    finally:
        c.close()
    assert ing.scan() == set()
    assert ing.matches("antigravity", conv / f"{CONV}.db-wal")
    assert ing.matches("antigravity", log / "acp-server-1.log")
    assert not ing.matches("antigravity", log / "notes.txt")
    assert not ing.matches("antigravity", conv / "x.txt")
    assert {p for _, p in ing.watch_roots()} == {conv, log}


def test_ingestor_retries_locked_db(tmp_path):
    conv = tmp_path / "antigravity-cli" / "conversations"
    conv.mkdir(parents=True)
    p = basic(conv)
    store = Store(tmp_path / "t.db")
    ing = Ingestor(store, {"antigravity": conv})
    holder = sqlite3.connect(p, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    assert ing.scan() == set()
    assert ing.status["antigravity"].state == "error"
    holder.execute("ROLLBACK")
    holder.close()
    assert ing.scan() == {"antigravity"}
    assert ing.status["antigravity"].state != "error"
    c = store.reader()
    try:
        assert c.execute("SELECT count(*) FROM turns").fetchone()[0] == 2
    finally:
        c.close()


def test_wal_copy_retries_once_on_torn_pair(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    p = basic(src, wal=True)
    calls = {"n": 0}
    real = antigravity._query

    def flaky(db):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.DatabaseError("malformed")
        return real(db)

    monkeypatch.setattr(antigravity, "_query", flaky)
    r = antigravity.parse(p, 0)
    assert calls["n"] == 2 and r.errors == [] and len(r.turns) == 2

    def broken(db):
        raise sqlite3.DatabaseError("malformed")

    monkeypatch.setattr(antigravity, "_query", broken)
    r = antigravity.parse(p, 0)
    assert r.errors and r.new_cursor == 0


def test_tokenless_generations_are_warnings_not_errors(tmp_path):
    p = tmp_path / f"{CONV}.db"
    make_db(p, [(0, gen_blob(inp=None, out=None, rid="a", last_step=0)),
                (1, gen_blob(inp=None, out=None, rid="b", last_step=2))],
            [(1, 15, step_meta("a", 1796760000)), (3, 15, step_meta("b", 1796760100))])
    r = antigravity.parse(p, 0)
    assert r.errors == [] and r.turns == []
    assert len(r.warnings) == 1 and "2 generation(s) without token counts" in r.warnings[0]


def test_ingestor_tokenless_db_is_not_error_state(tmp_path):
    conv = tmp_path / "conversations"
    conv.mkdir()
    make_db(conv / f"{CONV}.db", [(0, gen_blob(inp=None, out=None, rid="a", last_step=0))],
            [(1, 15, step_meta("a", 1796760000))])
    ing = Ingestor(Store(tmp_path / "t.db"), {"antigravity": conv})
    ing.scan()
    st = ing.status["antigravity"]
    assert st.state != "error"
    assert st.last_error == "1 conversations without token data"
    assert st.error_count == 1


def test_tokenless_notice_survives_incremental_parse(tmp_path):
    p = tmp_path / f"{CONV}.db"
    make_db(p, [(0, gen_blob(inp=None, out=None, rid="a", last_step=0)),
                (1, gen_blob(inp=None, out=None, rid="b", last_step=2))],
            [(1, 15, step_meta("a", 1796760000)), (3, 15, step_meta("b", 1796760100))])
    r = antigravity.parse(p, 2)
    assert len(r.warnings) == 1 and "2 generation(s) without token counts" in r.warnings[0]


def test_tokenless_notice_persists_across_restart(tmp_path, monkeypatch):
    conv = tmp_path / "conversations"
    conv.mkdir()
    make_db(conv / f"{CONV}.db", [(0, gen_blob(inp=None, out=None, rid="a", last_step=0))],
            [(1, 15, step_meta("a", 1796760000))])
    db = tmp_path / "t.db"
    Ingestor(Store(db), {"antigravity": conv}).scan()
    store2 = Store(db)
    ing2 = Ingestor(store2, {"antigravity": conv})
    monkeypatch.setattr(antigravity, "parse", lambda *a: pytest.fail("re-parsed"))
    ing2.scan()
    st = ing2.status["antigravity"]
    assert st.last_error == "1 conversations without token data" and st.error_count == 1


def test_store_migrates_cursors_without_note(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE cursors (source TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL)")
    c.execute("INSERT INTO cursors VALUES ('x', 1, 2)")
    c.commit(); c.close()
    s = Store(db)
    assert s.get_cursor("x") == (1, 2) and s.get_notes() == {}
    s.set_cursor("x", 1, 2, "n")
    assert s.get_notes() == {"x": "n"}
