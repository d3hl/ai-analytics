from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from ai_analytics.models import Cutoff, ParseResult, SessionMeta, Turn

GLOBS = ["*/*.jsonl", "*/*/subagents/*.jsonl"]  # relative to ~/.claude/projects
CUTOFF_RE = re.compile(r"usage limit|limit reached|hit your (usage )?limit|resets? (at|in) ", re.I)
FIELDS = frozenset({"input", "output", "cache_read", "cache_write_5m", "cache_write_1h"})


def _ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return " ".join(
        b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"
    )


def parse(path: Path, cursor: int) -> ParseResult:
    turns: list[Turn] = []
    cutoffs: list[Cutoff] = []
    errors: list[str] = []
    project: dict[str, str | None] = {}
    started: dict[str, datetime | None] = {}

    with open(path, "rb") as f:
        f.seek(cursor)
        data = f.read()
    end = data.rfind(b"\n") + 1  # bytes up to and including the last newline
    new_cursor = cursor + end

    for n, raw in enumerate(data[:end].split(b"\n")[:-1], 1):
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
            if not isinstance(d, dict):
                raise ValueError("not an object")
            sid = d.get("sessionId")
            if not sid:
                continue
            ts = _ts(d["timestamp"]) if d.get("timestamp") else None
            if sid not in project:
                project[sid], started[sid] = None, None
            if project[sid] is None and d.get("cwd"):
                project[sid] = d["cwd"]
            if ts and (started[sid] is None or ts < started[sid]):
                started[sid] = ts
            if d.get("type") != "assistant" or ts is None:
                continue
            msg = d.get("message") or {}
            model = msg.get("model")
            if model == "<synthetic>":
                text = _text(msg)
                if CUTOFF_RE.search(text):
                    cutoffs.append(Cutoff("claude", sid, ts, text))
                continue
            u = msg.get("usage") or {}
            cc = u.get("cache_creation")
            if cc is not None:
                w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
            else:
                w5, w1 = u.get("cache_creation_input_tokens"), 0 if "cache_creation_input_tokens" in u else None
            turns.append(Turn(
                agent="claude",
                session_id=sid,
                turn_key=f"{msg.get('id')}:{d.get('requestId')}",
                source=str(path),
                ts=ts,
                model=model,
                input=u.get("input_tokens"),
                output=u.get("output_tokens"),
                cache_read=u.get("cache_read_input_tokens"),
                cache_write_5m=w5,
                cache_write_1h=w1,
                reasoning=None,
                is_subagent=bool(d.get("isSidechain")),
            ))
        except (ValueError, TypeError, AttributeError, KeyError):
            errors.append(f"{path.name}: skipped malformed line {n} at/after byte {cursor}")
            continue

    sessions = [SessionMeta("claude", s, project[s], started[s]) for s in project]
    return ParseResult(turns, sessions, cutoffs, [], new_cursor, errors, FIELDS)
