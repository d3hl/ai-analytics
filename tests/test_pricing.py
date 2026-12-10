from datetime import datetime, timezone

import pytest

from ai_analytics.models import Turn
from ai_analytics.pricing import Price, load_prices, price_for, turn_value

P = lambda i: Price(i, i * 5, i / 10, i * 1.25, i * 2)


def mk(model="m", **kw):
    base = dict(agent="claude", session_id="s", turn_key="k", source="f",
                ts=datetime(2026, 1, 1, tzinfo=timezone.utc), model=model,
                input=0, output=0, cache_read=0, cache_write_5m=0,
                cache_write_1h=0, reasoning=None)
    base.update(kw)
    return Turn(**base)


def test_exact_beats_prefix():
    prices = {"claude-opus-5*": P(1), "claude-opus-5-5": P(2), "claude-*": P(3)}
    assert price_for("claude-opus-5-5", prices) == P(2)
    assert price_for("claude-opus-5-5-high", prices) == P(1)  # longest prefix
    assert price_for("claude-haiku", prices) == P(3)


def test_unknown_model_none():
    assert price_for("nope", {"a": P(1)}) is None
    assert price_for(None, {"a": P(1)}) is None
    assert turn_value(mk(model="nope"), {"a": P(1)}) is None


def test_value_math():
    prices = {"m": Price(3, 15, 0.30, 3.75, 6)}
    t = mk(input=1_000_000, cache_read=1_000_000)
    assert turn_value(t, prices) == pytest.approx(3.30)


def test_none_cache_is_zero_but_none_output_unpriced():
    prices = {"m": Price(3, 15, 0.30, 3.75, 6)}
    t = mk(input=1_000_000, output=1_000_000, cache_read=None,
           cache_write_5m=None, cache_write_1h=None)
    assert turn_value(t, prices) == pytest.approx(18.0)
    assert turn_value(mk(output=None), prices) is None
    assert turn_value(mk(input=None), prices) is None


def test_load_prices_real_file():
    from pathlib import Path
    prices = load_prices(Path(__file__).parent.parent / "prices.toml")
    assert price_for("claude-opus-5-5-high", prices) == prices["claude-opus-5-5*"]
    assert price_for("gemini-4-neon", prices) is None
