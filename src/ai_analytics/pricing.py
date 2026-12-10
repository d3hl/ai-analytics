from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .models import Turn


@dataclass(frozen=True)
class Price:
    """USD per 1M tokens."""

    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float


def load_prices(path: Path) -> dict[str, Price]:
    data = tomllib.loads(Path(path).read_text())
    return {k: Price(**{f: float(v[f]) for f in Price.__dataclass_fields__})
            for k, v in data.get("prices", {}).items()}


def price_for(model: str | None, prices: dict[str, Price]) -> Price | None:
    if model is None:
        return None
    if model in prices:
        return prices[model]
    best: str | None = None
    for key in prices:
        if key.endswith("*") and model.startswith(key[:-1]):
            if best is None or len(key) > len(best):
                best = key
    return prices[best] if best else None


def turn_value(t: Turn, prices: dict[str, Price]) -> float | None:
    p = price_for(t.model, prices)
    if p is None or t.input is None or t.output is None:
        return None
    return (
        t.input * p.input
        + t.output * p.output
        + (t.cache_read or 0) * p.cache_read
        + (t.cache_write_5m or 0) * p.cache_write_5m
        + (t.cache_write_1h or 0) * p.cache_write_1h
    ) / 1_000_000
