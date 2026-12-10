from __future__ import annotations

import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import zstandard

from ai_analytics.models import Cutoff, ParseResult, SessionMeta, Turn, VendorLimit

GLOBS = ["*/*/*/rollout-*.jsonl", "*/*/*/rollout-*.jsonl.zst"]  # relative to ~/.codex/sessions
CUTOFF_RE = re.compile(r"hit your usage limit", re.I)
FIELDS = frozenset({"input", "output", "cache_read", "cache_write_5m", "reasoning"})
COUNTERS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _lines_zst(path: Path) -> Iterator[bytes]:
    with open(path, "rb") as f, zstandard.ZstdDecompressor().stream_reader(f) as reader:
        yield from io.BufferedReader(reader, 1 << 20)


def _counters(usage: dict) -> dict[str, int]:
    return {k: int(usage.get(k) or 0) for k in COUNTERS}


def parse(path: Path, cursor: int) -> ParseResult:
    is_zst = path.name.endswith(".zst")
    if cursor == -1:
        return ParseResult([], [], [], [], -1, [], FIELDS)

    turns: list[Turn] = []
    sessions: list[SessionMeta] = []
    cutoffs: list[Cutoff] = []
    limits: list[VendorLimit] = []
    errors: list[str] = []
    seen_cutoffs: set[tuple] = set()

    sid: str | None = None
    model: str | None = None
    prev: dict[str, int] | None = None

    if is_zst:
        stream: Iterator[bytes] = _lines_zst(path)
        new_cursor = -1
    else:
        with open(path, "rb") as f:
            data = f.read()
        end = data.rfind(b"\n") + 1
        new_cursor = end
        stream = iter(data[:end].splitlines(keepends=True))

    offset = 0
    copied_until = 0  # forked subagent rollouts start with a copy of the parent's history
    for n, raw in enumerate(stream, 1):
        # lines before the cursor, and copied parent history, only rebuild state
        emit = (is_zst or offset >= cursor) and not (1 < n <= copied_until)
        offset += len(raw)
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
            if not isinstance(d, dict):
                raise ValueError("not an object")
            typ = d.get("type")
            p = d.get("payload")
            if typ == "session_meta":
                if not isinstance(p, dict):
                    raise ValueError("bad payload")
                sid = p.get("id") or sid
                start = p.get("subagent_history_start_ordinal")
                if isinstance(start, int) and not isinstance(start, bool):
                    copied_until = start  # 0-based index of the first line that is new
                if emit and sid:
                    started = _ts(p["timestamp"]) if p.get("timestamp") else None
                    sessions.append(SessionMeta("codex", sid, p.get("cwd"), started))
            elif typ == "turn_context":
                if isinstance(p, dict) and p.get("model"):
                    model = p["model"]
            elif typ == "event_msg":
                if not isinstance(p, dict):
                    raise ValueError("bad payload")
                ptype = p.get("type")
                ts = _ts(d["timestamp"]) if d.get("timestamp") else None
                if ptype == "token_count":
                    prev, errs = _token_count(
                        p, ts, sid, model, prev, emit, str(path), turns, limits, cutoffs,
                        seen_cutoffs,
                    )
                    if emit:
                        errors.extend(f"{path.name}: line {n}: {e}" for e in errs)
                else:
                    msg = _error_message(p)
                    if msg and CUTOFF_RE.search(msg) and sid and ts:
                        key = ("msg", ts, msg)
                        if key not in seen_cutoffs:
                            seen_cutoffs.add(key)
                            if emit:
                                cutoffs.append(Cutoff("codex", sid, ts, msg))
        except (ValueError, KeyError, TypeError, AttributeError):
            if emit:
                errors.append(f"{path.name}: skipped bad line {n}")
    if not is_zst:
        new_cursor = max(new_cursor, cursor)
    return ParseResult(turns, sessions, cutoffs, limits, new_cursor, errors, FIELDS)


def _error_message(p: dict) -> str | None:
    err = p.get("error")
    if isinstance(err, dict) and isinstance(err.get("message"), str):
        return err["message"]
    if p.get("type") == "error" and isinstance(p.get("message"), str):
        return p["message"]
    return None


def _token_count(p, ts, sid, model, prev, emit, source, turns, limits, cutoffs, seen):
    errs: list[str] = []
    if ts is None:
        raise ValueError("no timestamp")
    rl = p.get("rate_limits")
    if isinstance(rl, dict):
        for name in ("primary", "secondary"):
            w = rl.get(name)
            if not isinstance(w, dict) or w.get("window_minutes") is None:
                continue
            wm, pct = int(w["window_minutes"]), float(w["used_percent"])
            resets = datetime.fromtimestamp(int(w["resets_at"]), timezone.utc)
            if emit:
                limits.append(VendorLimit("codex", ts, wm, pct, resets))
            key = ("win", wm, resets)
            if pct >= 100 and sid and key not in seen:
                seen.add(key)
                if emit:
                    cutoffs.append(
                        Cutoff("codex", sid, ts, f"{wm}-minute window reached {pct:g}% of limit")
                    )
    info = p.get("info")
    if not isinstance(info, dict) or not isinstance(info.get("total_token_usage"), dict):
        return prev, errs
    usage = info["total_token_usage"]
    cur = _counters(usage)
    base = prev or dict.fromkeys(COUNTERS, 0)
    diff = {k: cur[k] - base[k] for k in COUNTERS}
    if any(v < 0 for v in diff.values()):
        diff = dict(cur)
        errs.append("token counter reset; using new total")
    elif not any(diff.values()):
        return cur, errs  # repeat of the previous snapshot
    if emit:
        if not sid:
            errs.append("token_count before session_meta; skipped")
        else:
            total = int(usage.get("total_tokens") or sum((cur["input_tokens"], cur["output_tokens"])))
            turns.append(Turn(
                agent="codex",
                session_id=sid,
                turn_key=f"{sid}:{total}",
                source=source,
                ts=ts,
                model=model,
                input=diff["input_tokens"] - diff["cached_input_tokens"],
                output=diff["output_tokens"],
                cache_read=diff["cached_input_tokens"],
                cache_write_5m=diff["cache_write_input_tokens"],
                cache_write_1h=None,
                reasoning=diff["reasoning_output_tokens"],
            ))
    return cur, errs
