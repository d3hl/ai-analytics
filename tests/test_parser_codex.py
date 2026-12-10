import json
from datetime import datetime, timezone
from pathlib import Path

import zstandard

from ai_analytics.parsers import codex

FIX = Path(__file__).parent / "fixtures" / "codex" / "rollout-x.jsonl"
SID = "01a23bb3-41b4-7971-bcc4-5ddda89f9741"


def test_diff_and_repeat_skipped():
    r = codex.parse(FIX, 0)
    assert len(r.turns) == 2
    assert r.turns[0].turn_key == f"{SID}:26446"
    assert r.turns[1].turn_key == f"{SID}:98073"
    t = r.turns[1]
    assert (t.input, t.cache_read, t.output, t.reasoning) == (71436 - 60928, 60928, 191, 0)
    assert r.fields_provided == frozenset(
        {"input", "output", "cache_read", "cache_write_5m", "reasoning"}
    )


def test_uncached_input():
    t = codex.parse(FIX, 0).turns[0]
    assert t.input == 26410 - 12288
    assert t.cache_read == 12288
    assert (t.cache_write_5m, t.cache_write_1h) == (0, None)


def test_reasoning_not_added():
    t = codex.parse(FIX, 0).turns[0]
    assert t.output == 36 and t.reasoning == 22
    assert t.model == "gpt-6.1-sol"
    assert t.agent == "codex" and t.session_id == SID
    assert t.ts.tzinfo is not None and t.ts.utcoffset() == timezone.utc.utcoffset(None)


def test_session_meta():
    r = codex.parse(FIX, 0)
    assert len(r.sessions) == 1
    assert (r.sessions[0].session_id, r.sessions[0].project) == (SID, "/home/user/proj")
    assert r.sessions[0].started is not None


def test_vendor_limits_and_cutoff():
    r = codex.parse(FIX, 0)
    assert {v.window_minutes for v in r.vendor_limits} == {300, 10080}
    assert len(r.vendor_limits) == 8  # 4 token_count events (incl. info-null) x 2 windows
    p = [v for v in r.vendor_limits if v.window_minutes == 300 and v.used_percent == 100.0]
    assert p and p[0].resets_at == datetime.fromtimestamp(1796301612, timezone.utc)
    window_cutoffs = [c for c in r.cutoffs if "hit your usage limit" not in c.message.lower()]
    assert len(window_cutoffs) == 1  # repeat of the 100% event deduped
    assert window_cutoffs[0].session_id == SID


def test_error_event_cutoff():
    r = codex.parse(FIX, 0)
    errs = [c for c in r.cutoffs if "hit your usage limit" in c.message.lower()]
    assert len(errs) == 1 and errs[0].session_id == SID


def test_zst_same_keys_as_jsonl(tmp_path):
    z = tmp_path / "rollout-x.jsonl.zst"
    z.write_bytes(zstandard.ZstdCompressor().compress(FIX.read_bytes()))
    rz = codex.parse(z, 0)
    rj = codex.parse(FIX, 0)
    assert {t.turn_key for t in rz.turns} == {t.turn_key for t in rj.turns}
    assert rz.new_cursor == -1
    done = codex.parse(z, -1)
    assert done.turns == [] and done.new_cursor == -1


def test_resume_mid_file_keeps_diff():
    lines = FIX.read_bytes().splitlines(keepends=True)
    cursor = sum(len(x) for x in lines[:4])  # through first token_count
    r1 = codex.parse(FIX, 0)
    r2 = codex.parse(FIX, cursor)
    assert [t.turn_key for t in r2.turns] == [r1.turns[1].turn_key]
    assert r2.turns[0].output == 191 and r2.turns[0].model == "gpt-6.1-sol"
    assert r2.turns[0].session_id == SID
    assert r2.new_cursor == FIX.stat().st_size


def test_partial_last_line_not_consumed(tmp_path):
    data = FIX.read_bytes()
    p = tmp_path / "rollout-a.jsonl"
    p.write_bytes(data + b'{"type":"event_ms')
    r = codex.parse(p, 0)
    assert r.new_cursor == len(data) and r.errors == []


def test_bad_lines_skipped_without_content(tmp_path):
    p = tmp_path / "rollout-a.jsonl"
    bad = [
        b"not json SECRET\n",
        b'{"type":"event_msg","payload":"SECRET"}\n',
        b'{"type":"event_msg","timestamp":"SECRET","payload":{"type":"token_count","info":{}}}\n',
    ]
    p.write_bytes(b"".join(bad) + FIX.read_bytes())
    r = codex.parse(p, 0)
    assert len(r.turns) == 2
    assert r.errors and all("SECRET" not in e for e in r.errors)


def test_counter_reset_uses_new_total(tmp_path):
    lines = FIX.read_text().splitlines()
    d = json.loads(lines[5])  # second distinct token_count (98073)
    u = d["payload"]["info"]["total_token_usage"]
    for k in u:
        u[k] = 10
    lines[5] = json.dumps(d)
    p = tmp_path / "rollout-a.jsonl"
    p.write_text("\n".join(lines) + "\n")
    r = codex.parse(p, 0)
    assert r.turns[1].output == 10 and r.turns[1].cache_read == 10
    assert any("reset" in e for e in r.errors)


def test_globs():
    assert codex.GLOBS == ["*/*/*/rollout-*.jsonl", "*/*/*/rollout-*.jsonl.zst"]


def _tc(ts, total, out):
    return {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": total - out, "cached_input_tokens": 0,
                              "output_tokens": out, "reasoning_output_tokens": 0,
                              "total_tokens": total}}}}


def test_forked_subagent_copied_history_not_emitted(tmp_path):
    meta = {"timestamp": "2026-01-01T00:00:00Z", "type": "session_meta", "payload": {
        "id": "child", "cwd": "/p", "timestamp": "2026-01-01T00:00:00Z",
        "parent_thread_id": "parent", "subagent_history_start_ordinal": 3}}
    lines = [meta,
             {"timestamp": "2026-01-01T00:00:00Z", "type": "turn_context", "payload": {"model": "m"}},
             _tc("2026-01-01T00:00:00Z", 700000, 1000),   # copied from the parent, index 2
             _tc("2026-01-01T00:00:05Z", 700500, 1500)]   # first new turn, index 3
    f = tmp_path / "rollout-child.jsonl"
    f.write_text("".join(json.dumps(x) + "\n" for x in lines))
    r = codex.parse(f, 0)
    assert [t.turn_key for t in r.turns] == ["child:700500"]
    assert r.turns[0].output == 500 and r.turns[0].input == 0  # delta over the copied total
    assert [s.session_id for s in r.sessions] == ["child"]
