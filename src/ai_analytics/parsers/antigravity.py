"""Antigravity (agy) parser: per-generation token usage from conversation SQLite files.

Field paths come from docs/superpowers/notes/antigravity-format.md (no published schema, so
every decode step is defensive and error messages never include blob content).

Cursor semantics (conversation DBs): the next ``gen_metadata.idx`` to read, i.e. highest
idx emitted + 1. A generation whose timestamp is not known yet (planner step not written,
call still in flight) is NOT emitted and holds the cursor at its idx; later generations are
re-emitted on the next parse, which the store upserts idempotently by turn_key. Once a later
generation has a timestamp, an earlier one without a planner step is considered aborted and
is stamped with the time of the step it was issued after (``last_step_index``), so it never
blocks forever.

Read-only guarantee: WAL-mode DBs are copied (db + -wal, never -shm) into a temp dir and the
copy is read, because opening a WAL DB in place can create -shm/-wal next to the source.
Rollback-journal DBs are opened in place with ``mode=ro``.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

from ai_analytics.models import Cutoff, ParseResult, SessionMeta, Turn

GLOBS = ["*.db"]  # relative to ~/.gemini/antigravity-cli/conversations
LOG_GLOBS = ["*.log"]  # relative to ~/.gemini/antigravity-cli/log
FIELDS = frozenset({"input", "output", "cache_read", "reasoning"})
PLANNER = 15


class _NoTokens(ValueError):
    """Generation carries no token counts: a data fact, not a decode failure."""


class _Bad(ValueError):
    """Malformed protobuf or missing field. Messages are static and content-free."""


# --- minimal protobuf walker ---------------------------------------------------
def _varint(buf, i: int) -> tuple[int, int]:
    n = shift = 0
    for _ in range(10):
        if i >= len(buf):
            raise _Bad("truncated varint")
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i
        shift += 7
    raise _Bad("varint too long")


def _fields(buf) -> list[tuple[int, int, object]]:
    """Shallow decode: length-delimited values are returned as bytes, not recursed into."""
    out: list[tuple[int, int, object]] = []
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        field, wt = key >> 3, key & 7
        if field == 0:
            raise _Bad("bad field number")
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 1:
            if i + 8 > n:
                raise _Bad("truncated fixed64")
            v, i = int.from_bytes(buf[i:i + 8], "little"), i + 8
        elif wt == 2:
            ln, i = _varint(buf, i)
            if i + ln > n:
                raise _Bad("truncated field")
            v, i = bytes(buf[i:i + ln]), i + ln
        elif wt == 5:
            if i + 4 > n:
                raise _Bad("truncated fixed32")
            v, i = int.from_bytes(buf[i:i + 4], "little"), i + 4
        else:
            raise _Bad("unsupported wire type")
        out.append((field, wt, v))
    return out


def _get(fs, field: int, wt: int):
    for f, w, v in fs:
        if f == field and w == wt:
            return v
    return None


def _all(fs, field: int, wt: int) -> list:
    return [v for f, w, v in fs if f == field and w == wt]


def _str(v) -> str | None:
    if v is None:
        return None
    try:
        return v.decode("utf-8")
    except UnicodeDecodeError:
        raise _Bad("invalid utf-8") from None


def _ts(msg) -> datetime | None:
    """{1: epoch seconds, 2: nanos} -> aware UTC datetime, or None when absent/implausible."""
    if msg is None:
        return None
    fs = _fields(msg)
    secs = _get(fs, 1, 0)
    if secs is None or not 946684800 <= secs <= 4102444800:  # 2000..2100
        return None
    nanos = _get(fs, 2, 0) or 0
    if nanos >= 1_000_000_000:
        nanos = 0
    return datetime.fromtimestamp(secs, timezone.utc) + timedelta(microseconds=nanos // 1000)


# --- sqlite access ---------------------------------------------------------------
def _is_wal(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            h = f.read(20)
        return len(h) >= 20 and h[:16] == b"SQLite format 3\x00" and h[18] == 2 and h[19] == 2
    except OSError:
        return False


def _connect(db: Path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
    c.execute("PRAGMA query_only=ON")
    return c


def _sig(p: Path):
    try:
        st = p.stat()
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _copy_wal_pair(path: Path, tmp: str) -> Path:
    """Copy -wal first, then the db, then re-check the -wal; recopy if it changed."""
    wal = path.with_name(path.name + "-wal")
    db = Path(tmp) / path.name
    for _ in range(3):
        before = _sig(wal)
        if before is not None:
            shutil.copyfile(wal, Path(tmp) / wal.name)
        shutil.copyfile(path, db)
        if _sig(wal) == before:
            break
    return db


def _query(db: Path):
    c = _connect(db)
    try:
        gens = c.execute("SELECT idx, data FROM gen_metadata ORDER BY idx").fetchall()
        steps = c.execute("SELECT idx, step_type, metadata FROM steps").fetchall()
        row = c.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
    finally:
        c.close()
    return gens, steps, (row[0] if row else None)


def _load(path: Path):
    """Return (gen_rows, step_rows, traj_blob); raises sqlite3.Error / OSError."""
    if not _is_wal(path):
        return _query(path)
    last: Exception | None = None
    for _ in range(2):  # a checkpoint mid-copy can tear the pair: retry once
        tmp = tempfile.mkdtemp(prefix="aa-agy-")
        try:
            return _query(_copy_wal_pair(path, tmp))
        except sqlite3.DatabaseError as e:
            last = e
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    raise last  # type: ignore[misc]


# --- decoding ---------------------------------------------------------------------
def _workspace(blob) -> tuple[str | None, datetime | None]:
    if not blob:
        return None, None
    fs = _fields(blob)
    started = _ts(_get(fs, 2, 2))
    paths = []
    for v in _all(fs, 7, 2):
        s = _str(v)
        if s:
            paths.append(unquote(s[7:] if s.startswith("file://") else s))
    for p in paths:
        if p != "/tmp" and not p.startswith("/tmp/"):
            return p, started
    return (paths[0] if paths else None), started


class _Gen:
    __slots__ = ("idx", "rid", "last_step", "model", "enum", "usage")


def _decode_gen(idx: int, data) -> _Gen:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise _Bad("no data")
    m = _get(_fields(data), 1, 2)
    if m is None:
        raise _Bad("no generation message")
    mf = _fields(m)
    u = _get(mf, 4, 2)
    if u is None:
        raise _Bad("no usage message")
    uf = _fields(u)
    inp, out = _get(uf, 2, 0), _get(uf, 3, 0)
    if inp is None and out is None:
        raise _NoTokens("no token counts")
    g = _Gen()
    g.idx = idx
    g.rid = _str(_get(uf, 7, 2))
    g.model = _str(_get(mf, 19, 2))
    g.enum = _get(uf, 1, 0)
    g.last_step = None
    for kv in _all(mf, 20, 2):
        kf = _fields(kv)
        key, val = _str(_get(kf, 1, 2)), _str(_get(kf, 2, 2))
        if key == "last_step_index" and val and val.isdigit():
            g.last_step = int(val)
        elif key == "model_enum" and g.enum is None and val:
            mt = re.fullmatch(r"MODEL_PLACEHOLDER_M(\d+)", val)
            if mt:
                g.enum = int(mt.group(1))
    if inp is None:  # without uncached input the cache split is unknowable: usage is None
        g.usage = (None, None, None, None)
    else:
        cache = _get(uf, 5, 0)
        # 1.4.3 already includes thinking; 1.4.10 is informational only
        g.usage = (inp, out, 0 if cache is None else cache, _get(uf, 10, 0))
    return g


def parse(path: Path, cursor: int) -> ParseResult:
    def fail(msg: str) -> ParseResult:
        return ParseResult([], [], [], [], cursor, [f"{path.name}: {msg}"], FIELDS)

    try:
        gen_rows, step_rows, traj = _load(path)
    except sqlite3.OperationalError:
        return fail("database busy or unreadable; will retry")
    except (sqlite3.Error, OSError):
        return fail("not a readable database")

    errors: list[str] = []
    conv = path.stem

    project = started = None
    try:
        project, started = _workspace(traj)
    except _Bad:
        errors.append(f"{path.name}: bad trajectory metadata")
    sessions = [SessionMeta("antigravity", conv, project, started)]

    # step timestamps: by provider response id (planner steps) and by step idx
    ts_by_rid: dict[str, datetime] = {}
    planner_ts: dict[int, datetime] = {}
    any_ts: dict[int, datetime] = {}
    for sidx, stype, meta in step_rows:
        try:
            if not isinstance(meta, (bytes, bytearray)):
                continue
            mf = _fields(meta)
            t = _ts(_get(mf, 1, 2))
            if t is None:
                continue
            any_ts[sidx] = t
            if stype == PLANNER:
                planner_ts[sidx] = t
                nine = _get(mf, 9, 2)
                rid = _str(_get(_fields(nine), 7, 2)) if nine is not None else None
                if rid:
                    ts_by_rid[rid] = t
        except _Bad:
            continue

    gens: list[_Gen] = []
    notokens = 0
    for idx, data in gen_rows:
        try:
            gens.append(_decode_gen(idx, data))
        except _NoTokens:
            notokens += 1  # counted over ALL generations so the notice survives incremental parses
        except _Bad as e:
            if idx >= cursor:
                errors.append(f"{path.name}: gen {idx}: {e}")

    enum_name = {g.enum: g.model for g in gens if g.enum is not None and g.model}

    def strict_ts(g: _Gen):
        t = ts_by_rid.get(g.rid) if g.rid else None
        if t is None and g.last_step is not None:
            t = planner_ts.get(g.last_step + 1)
        return t

    resolved = {g.idx: strict_ts(g) for g in gens}
    last_resolved = max((i for i, t in resolved.items() if t is not None), default=-1)

    turns: list[Turn] = []
    pending: list[int] = []
    for g in gens:
        if g.idx < cursor:
            continue
        t = resolved[g.idx]
        if t is None and g.idx < last_resolved and g.last_step is not None:
            t = any_ts.get(g.last_step)  # aborted call: approximate with its preceding step
        if t is None:
            if g.idx >= last_resolved:
                pending.append(g.idx)
            else:
                errors.append(f"{path.name}: gen {g.idx}: no timestamp")
            continue
        inp, out, cache, think = g.usage
        turns.append(Turn(
            agent="antigravity", session_id=conv, turn_key=f"{conv}:{g.idx}",
            source=str(path), ts=t, model=g.model or enum_name.get(g.enum),
            input=inp, output=out, cache_read=cache,
            cache_write_5m=None, cache_write_1h=None, reasoning=think,
        ))

    top = max((i for i, _ in gen_rows), default=cursor - 1) + 1
    new_cursor = max(cursor, min(pending) if pending else top)
    warnings = [f"{path.name}: {notokens} generation(s) without token counts"] if notokens else []
    return ParseResult(turns, sessions, [], [], new_cursor, errors, FIELDS, warnings)


# --- quota log ------------------------------------------------------------------
QUOTA_RE = re.compile(
    r"^[EWIF](\d\d)(\d\d) (\d\d):(\d\d):(\d\d)\.\d+\s.*\(ResourceExhausted, HTTP 429\)"
)
QUOTA_MSG = "HTTP 429 ResourceExhausted"


def parse_quota_log(path: Path, cursor: int) -> ParseResult:
    """Byte-offset incremental scan of a glog file for quota cut-offs.

    Lines are ``E<MMDD> <HH:MM:SS.micro> ...`` in machine-local time with no year; the year is
    inferred from the file mtime (a date later than the mtime belongs to the previous year).
    No conversation id is logged, so session_id is "".
    """
    with open(path, "rb") as f:
        mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        f.seek(cursor)
        data = f.read()
    end = data.rfind(b"\n") + 1
    cutoffs: list[Cutoff] = []
    errors: list[str] = []
    seen: set[datetime] = set()
    for raw in data[:end].splitlines():
        if b"ResourceExhausted, HTTP 429" not in raw:
            continue
        m = QUOTA_RE.match(raw.decode("utf-8", "replace"))
        if not m:
            continue
        try:
            mo, d, hh, mi, ss = map(int, m.groups())
            naive = datetime(mtime.year, mo, d, hh, mi, ss)
            if naive > mtime.replace(tzinfo=None) + timedelta(days=1):
                naive = naive.replace(year=mtime.year - 1)
            ts = naive.astimezone().astimezone(timezone.utc)
        except (ValueError, OverflowError):
            errors.append(f"{path.name}: skipped bad quota line")
            continue
        if ts not in seen:
            seen.add(ts)
            cutoffs.append(Cutoff("antigravity", "", ts, QUOTA_MSG))
    return ParseResult([], [], cutoffs, [], cursor + end, errors, frozenset())
