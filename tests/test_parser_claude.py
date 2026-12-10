from datetime import timezone
from pathlib import Path

from ai_analytics.parsers import claude

FIX = Path(__file__).parent / "fixtures" / "claude" / "-home-user-proj"
SID = "7289ff62-37a6-44a2-a49e-8ca9eefc80ac"
MAIN = FIX / f"{SID}.jsonl"
SUB = FIX / SID / "subagents" / "agent-x.jsonl"


def test_turn_fields():
    r = claude.parse(MAIN, 0)
    t = r.turns[0]
    assert t.agent == "claude"
    assert (t.input, t.output, t.cache_read) == (2, 131, 21717)
    assert (t.cache_write_5m, t.cache_write_1h) == (0, 26946)
    assert t.model == "claude-sonnet-5-5"
    assert t.ts.tzinfo is not None and t.ts.utcoffset() == timezone.utc.utcoffset(None)
    assert t.is_subagent is False
    assert r.fields_provided == frozenset(
        {"input", "output", "cache_read", "cache_write_5m", "cache_write_1h"}
    )


def test_repeated_message_id_one_key():
    r = claude.parse(MAIN, 0)
    keys = [t.turn_key for t in r.turns]
    assert keys[0] == "msg_011ChS6HEqdZp5eUDRtzboQW:req_011ChS6HEX2sLNduSjYYXuJa"
    assert keys[0] == keys[1]
    assert keys[2] == keys[3]
    assert keys[0] != keys[2]


def test_subagent_rolls_to_parent():
    r = claude.parse(SUB, 0)
    assert r.turns
    assert all(t.session_id == MAIN.stem and t.is_subagent is True for t in r.turns)
    assert r.turns[0].cache_write_5m == 17725


def test_synthetic_is_cutoff_not_turn():
    r = claude.parse(MAIN, 0)
    assert len(r.cutoffs) == 1
    assert r.cutoffs[0].session_id == SID
    assert "limit reached" in r.cutoffs[0].message
    assert all(t.model != "<synthetic>" for t in r.turns)


def test_session_meta():
    r = claude.parse(MAIN, 0)
    assert len(r.sessions) == 1
    s = r.sessions[0]
    assert (s.session_id, s.project) == (SID, "/home/user/proj")
    assert s.started == min(t.ts for t in r.turns)


def test_partial_last_line_not_consumed(tmp_path):
    data = MAIN.read_bytes()
    p = tmp_path / "s.jsonl"
    p.write_bytes(data + b'{"type":"assist')
    r = claude.parse(p, 0)
    assert r.new_cursor == len(data)
    assert r.errors == []


def test_resume_from_cursor():
    r = claude.parse(MAIN, 0)
    r2 = claude.parse(MAIN, r.new_cursor)
    assert r2.turns == [] and r2.new_cursor == r.new_cursor


def test_bad_json_line_skipped_without_content(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b"not json SECRET\n" + MAIN.read_bytes())
    r = claude.parse(p, 0)
    assert r.turns and r.new_cursor == p.stat().st_size
    assert len(r.errors) == 1 and "SECRET" not in r.errors[0]


def test_missing_cache_creation_falls_back_to_5m(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(
        '{"type":"assistant","sessionId":"s","requestId":"r","timestamp":"2026-01-01T00:00:00Z",'
        '"message":{"id":"m","model":"x","usage":{"input_tokens":1,"output_tokens":2,'
        '"cache_read_input_tokens":3,"cache_creation_input_tokens":9}}}\n'
    )
    t = claude.parse(p, 0).turns[0]
    assert (t.cache_write_5m, t.cache_write_1h) == (9, 0)


def test_globs():
    assert claude.GLOBS == ["*/*.jsonl", "*/*/subagents/*.jsonl"]


def test_malformed_valid_json_line_is_skipped_not_fatal(tmp_path):
    good = MAIN.read_text().splitlines()[0]
    bad = ['{"sessionId":"s","type":"assistant","timestamp":"garbage"}',
           '{"sessionId":"s","type":"assistant","timestamp":"2026-01-01T00:00:00Z","message":"x"}']
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join([*bad, good]) + "\n")
    r = claude.parse(f, 0)
    assert len(r.errors) == 2
    assert all("garbage" not in e and '"x"' not in e for e in r.errors)
