from datetime import datetime, timedelta, timezone

import pytest

from ai_analytics.limits import ceiling_from, fixed_start_window, limit_cards
from ai_analytics.models import Cutoff, ParseResult, Turn, VendorLimit
from ai_analytics.pricing import Price
from ai_analytics.store import Store

H = timedelta(hours=1)
NOW = datetime(2026, 3, 10, 12, tzinfo=timezone.utc)
PRICES = {"m": Price(1e6, 1e6, 1e6, 1e6, 1e6)}  # value == output tokens


def mk(key, ts, output, agent="claude", model="m"):
    return Turn(agent, "s", key, "f", ts, model, 0, output, 0, None, None, None)


def build(tmp_path, turns=(), cutoffs=(), vlimits=()):
    s = Store(tmp_path / "d.db")
    s.add(ParseResult(list(turns), [], list(cutoffs), list(vlimits), 0, [], frozenset()))
    return s


def card(cards, agent, window):
    return next(c for c in cards if c.agent == agent and c.window == window)


def test_fixed_start_window_rolls():
    t0 = NOW - 10 * H
    times = [t0, t0 + 1 * H, t0 + 6 * H]
    start, end = fixed_start_window(times, 5 * H, NOW)
    assert start == t0 + 6 * H and end == start + 5 * H


def test_window_expired_none():
    t0 = NOW - 6 * H
    assert fixed_start_window([t0], 5 * H, NOW) is None
    assert fixed_start_window([], 5 * H, NOW) is None


def test_ceiling_from_calibration():
    c = ceiling_from([4 / 40 * 100], [])
    assert c.value == pytest.approx(10.0) and c.tentative and c.n_readings == 1
    c = ceiling_from([10.0, 12.0], [])
    assert c.value == pytest.approx(11.0) and not c.tentative


def test_cutoff_counts_as_100():
    c = ceiling_from([], [7.0])
    assert c.value == 7.0 and c.n_cutoffs == 1 and c.tentative


def test_no_samples_no_ceiling():
    c = ceiling_from([], [])
    assert c.value is None and c.n_readings == 0 and c.n_cutoffs == 0


def test_six_cards_even_empty(tmp_path):
    cards = limit_cards(build(tmp_path), PRICES, NOW)
    assert len(cards) == 6
    for c in cards:
        assert c.used_value == 0.0 and c.ceiling.value is None and c.used_percent is None
    assert card(cards, "antigravity", "5h").rule_confirmed is False
    assert card(cards, "claude", "5h").rule_confirmed is True


def test_claude_calibration_sets_ceiling_and_percent(tmp_path):
    s = build(tmp_path, [mk("a", NOW - 2 * H, 4), mk("b", NOW - 1 * H, 2)])
    # at ts = NOW-1h the 5h window holds $6; 60% -> ceiling 10
    s.add_calibration("claude", "5h", NOW - 1 * H, 60.0)
    c = card(limit_cards(s, PRICES, NOW), "claude", "5h")
    assert c.used_value == 6.0
    assert c.ceiling.value == pytest.approx(10.0) and c.ceiling.n_readings == 1
    assert c.percent_source == "ceiling" and c.used_percent == pytest.approx(60.0)
    assert c.start == NOW - 2 * H and c.resets_at == NOW + 3 * H


def test_week_rolling_and_unpriced_skipped(tmp_path):
    s = build(tmp_path, [mk("a", NOW - 3 * 24 * H, 5), mk("u", NOW - 1 * H, 99, model="x")])
    s.add_calibration("claude", "week", NOW - 1 * H, 50.0)
    c = card(limit_cards(s, PRICES, NOW), "claude", "week")
    assert c.used_value == 5.0 and c.ceiling.value is None  # window holds an unpriced turn
    s1 = build(tmp_path / "p", [mk("a", NOW - 3 * 24 * H, 5), mk("u", NOW + H, 99, model="x")])
    s1.add_calibration("claude", "week", NOW - 1 * H, 50.0)
    assert card(limit_cards(s1, PRICES, NOW), "claude", "week").ceiling.value == pytest.approx(10.0)
    # window containing only unpriced turns yields no sample
    s2 = build(tmp_path / "x", [mk("u", NOW - 1 * H, 99, model="x")])
    s2.add_calibration("claude", "5h", NOW, 50.0)
    assert card(limit_cards(s2, PRICES, NOW), "claude", "5h").ceiling.value is None


def test_unpriced_window_usage_is_none_not_zero(tmp_path):
    s = build(tmp_path, [mk("u", NOW - 1 * H, 99, model="x")])
    cards = limit_cards(s, PRICES, NOW)
    for w in ("5h", "week"):
        c = card(cards, "claude", w)
        assert c.used_value is None and c.used_percent is None
    # no turns at all is a genuine zero
    assert card(limit_cards(s, PRICES, NOW), "codex", "week").used_value == 0.0


def test_cutoff_feeds_5h_ceiling(tmp_path):
    t = NOW - 2 * H
    s = build(tmp_path, [mk("a", t, 8, agent="antigravity")],
              cutoffs=[Cutoff("antigravity", "", t + H, "quota")])
    c = card(limit_cards(s, PRICES, NOW), "antigravity", "5h")
    assert c.ceiling.value == 8.0 and c.ceiling.n_cutoffs == 1
    assert c.used_percent == pytest.approx(100.0)


def test_codex_uses_vendor_percent(tmp_path):
    resets = NOW + 2 * H
    start = resets - timedelta(minutes=300)
    s = build(tmp_path, [mk("a", start + H, 3, agent="codex")], vlimits=[
        VendorLimit("codex", start + H / 4, 300, 4.0, resets),   # <5% ignored
        VendorLimit("codex", start + H, 300, 20.0, resets),  # earlier reading
        VendorLimit("codex", NOW - H, 300, 30.0, resets),        # latest, used
    ])
    c = card(limit_cards(s, PRICES, NOW), "codex", "5h")
    assert c.percent_source == "vendor" and c.used_percent == 30.0
    assert c.start == start and c.resets_at == resets and c.used_value == 3.0
    # one sample per window: 3 / 30% -> 10
    assert c.ceiling.value == pytest.approx(10.0) and c.ceiling.n_readings == 1
    assert card(limit_cards(s, PRICES, NOW), "codex", "week").used_percent is None


def test_codex_expired_window_zero(tmp_path):
    resets = NOW - H
    s = build(tmp_path, vlimits=[VendorLimit("codex", NOW - 2 * H, 300, 50.0, resets)])
    c = card(limit_cards(s, PRICES, NOW), "codex", "5h")
    assert c.used_value == 0.0 and c.start is None and c.used_percent == 0.0


def test_over_100_not_clamped(tmp_path):
    s = build(tmp_path, [mk("a", NOW - H, 30)])
    s.add_calibration("claude", "5h", NOW - 2 * H, 50.0)  # window then empty -> no sample
    s.add_calibration("claude", "5h", NOW - H, 100.0)     # ceiling 30
    s.add_calibration("claude", "5h", NOW - H, 300.0)     # 10 -> median 20
    c = card(limit_cards(s, PRICES, NOW), "claude", "5h")
    assert c.ceiling.value == pytest.approx(20.0)
    assert c.used_percent == pytest.approx(150.0)


def test_codex_week_cutoff_lands_in_week(tmp_path):
    t = NOW - 2 * H
    s = build(tmp_path, [mk("a", t, 9, agent="codex")], cutoffs=[
        Cutoff("codex", "s", t + H, "10080-minute window reached 100% of limit")])
    cards = limit_cards(s, PRICES, NOW)
    assert card(cards, "codex", "week").ceiling.n_cutoffs == 1
    assert card(cards, "codex", "week").ceiling.value == 9.0
    assert card(cards, "codex", "5h").ceiling.n_cutoffs == 0


def test_codex_100_percent_is_one_sample(tmp_path):
    resets = NOW + 2 * H
    start = resets - timedelta(minutes=300)
    s = build(tmp_path, [mk("a", start + H, 6, agent="codex")],
              cutoffs=[Cutoff("codex", "s", NOW - H, "300-minute window reached 100% of limit")],
              vlimits=[VendorLimit("codex", NOW - H, 300, 100.0, resets)])
    c = card(limit_cards(s, PRICES, NOW), "codex", "5h")
    assert c.ceiling.n_readings + c.ceiling.n_cutoffs == 1 and c.ceiling.tentative


def test_fixed_start_restarts_after_gap():
    t = [NOW - 20 * H, NOW - 19 * H, NOW - 9 * H, NOW - 8 * H, NOW - 4 * H]
    assert fixed_start_window(t, 5 * H, NOW)[0] == NOW - 4 * H  # chain restarted at -9h
    t2 = [NOW - 30 * H, NOW - 28 * H, NOW - 4 * H, NOW - 3 * H]
    assert fixed_start_window(t2, 5 * H, NOW)[0] == NOW - 4 * H  # post-gap turn


def test_fixed_start_continuous_chain_anchors_at_first_turn():
    # no >=5h gap: documented approximation, walk begins at the first turn given
    cont = [NOW - 10 * H + i * 2 * H for i in range(5)]  # -10,-8,-6,-4,-2
    assert fixed_start_window(cont, 5 * H, NOW)[0] == NOW - 4 * H
    # same turns minus the first: a different phase, showing the dependence on the anchor
    assert fixed_start_window(cont[1:], 5 * H, NOW)[0] == NOW - 2 * H


def test_window_with_any_unpriced_turn_yields_no_sample(tmp_path):
    t = NOW - 2 * H
    s = build(tmp_path, [mk("a", t, 8, agent="antigravity"),
                         mk("b", t + H // 2, 5, agent="antigravity", model="unknown")],  # 38% unpriced
              cutoffs=[Cutoff("antigravity", "", t + H, "quota")])
    c = card(limit_cards(s, PRICES, NOW), "antigravity", "5h")
    assert c.ceiling.value is None and c.ceiling.n_cutoffs == 0


def _cut_ceiling(tmp_path, priced, unpriced):
    t = NOW - 2 * H
    s = build(tmp_path, [mk("a", t, priced, agent="antigravity"),
                         mk("b", t + H // 2, unpriced, agent="antigravity", model="unknown")],
              cutoffs=[Cutoff("antigravity", "", t + H, "quota")])
    return card(limit_cards(s, PRICES, NOW), "antigravity", "5h").ceiling


def test_small_unpriced_share_keeps_sample_but_marks_partial(tmp_path):
    c = _cut_ceiling(tmp_path, 95, 5)  # 5% unpriced tokens
    assert c.value == 95.0 and c.n_cutoffs == 1 and c.partial is True


def test_large_unpriced_share_skips_sample(tmp_path):
    c = _cut_ceiling(tmp_path, 50, 50)
    assert c.value is None and c.n_cutoffs == 0 and c.partial is False


def test_fully_priced_ceiling_not_partial(tmp_path):
    t = NOW - 2 * H
    s = build(tmp_path, [mk("a", t, 8, agent="antigravity")],
              cutoffs=[Cutoff("antigravity", "", t + H, "quota")])
    assert not card(limit_cards(s, PRICES, NOW), "antigravity", "5h").ceiling.partial


def test_used_partial_flags_mixed_window(tmp_path):
    s = build(tmp_path, [mk("a", NOW - 2 * H, 95), mk("b", NOW - H, 5, model="unknown")])
    c = card(limit_cards(s, PRICES, NOW), "claude", "5h")
    assert c.used_value == 95.0 and c.used_partial is True


def test_used_partial_false_when_all_priced_or_no_turns(tmp_path):
    s = build(tmp_path, [mk("a", NOW - 2 * H, 95)])
    cards = limit_cards(s, PRICES, NOW)
    assert card(cards, "claude", "5h").used_partial is False
    assert card(cards, "codex", "5h").used_partial is False
