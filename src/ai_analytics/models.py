from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

Agent = Literal["claude", "codex", "antigravity"]


@dataclass(frozen=True)
class Turn:
    agent: Agent
    session_id: str
    turn_key: str
    source: str  # file path
    ts: datetime  # tz-aware UTC
    model: str | None
    input: int | None  # uncached input only
    output: int | None  # includes reasoning where vendor bills it so
    cache_read: int | None
    cache_write_5m: int | None
    cache_write_1h: int | None
    reasoning: int | None  # informational, never added to output
    is_subagent: bool = False


@dataclass(frozen=True)
class SessionMeta:
    agent: Agent
    session_id: str
    project: str | None
    started: datetime | None


@dataclass(frozen=True)
class Cutoff:
    agent: Agent
    session_id: str
    ts: datetime
    message: str


@dataclass(frozen=True)
class VendorLimit:
    agent: Agent
    ts: datetime
    window_minutes: int
    used_percent: float
    resets_at: datetime


@dataclass
class ParseResult:
    turns: list[Turn]
    sessions: list[SessionMeta]
    cutoffs: list[Cutoff]
    vendor_limits: list[VendorLimit]
    new_cursor: int
    errors: list[str]
    fields_provided: frozenset[str]  # e.g. {"input", "output", "cache_read", ...}
    warnings: list[str] = field(default_factory=list)  # data facts, not parse failures
