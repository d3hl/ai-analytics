import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
from redact_fixture import redact_line  # noqa: E402


def test_strips_text_keeps_usage():
    line = json.dumps({
        "type": "assistant",
        "cwd": "/home/d3/x/proj",
        "message": {
            "model": "claude-x",
            "content": [{"type": "text", "text": "secret"}],
            "usage": {"output_tokens": 7},
        },
    })
    out = redact_line(line)
    assert "secret" not in out
    assert '"output_tokens": 7' in out
    assert json.loads(out)["cwd"] == "/home/user/proj"
    assert json.loads(out)["message"]["model"] == "claude-x"


def test_synthetic_text_kept():
    line = json.dumps({"message": {"model": "<synthetic>", "content": [{"type": "text", "text": "limit reached"}]}})
    assert "limit reached" in redact_line(line)
