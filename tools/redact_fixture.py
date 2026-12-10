"""Redact Claude Code JSONL lines so fixtures hold no prompt/response/tool text.

Usage: python3 -I tools/redact_fixture.py < in.jsonl > out.jsonl
"""
import json
import sys

KEEP = {
    "type", "role", "model", "id", "requestId", "timestamp", "sessionId", "uuid",
    "parentUuid", "isSidechain", "agentId", "stop_reason",
}


def _walk(obj, key=None, keep_all=False):
    if isinstance(obj, dict):
        keep_all = keep_all or obj.get("model") == "<synthetic>"
        return {k: _walk(v, k, keep_all) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_walk(v, key, keep_all) for v in obj]
    if isinstance(obj, str):
        if key == "cwd":
            return "/home/user/" + obj.rstrip("/").rsplit("/", 1)[-1]
        if keep_all or key in KEEP:
            return obj
        return "<redacted>"
    return obj


def redact_line(line: str) -> str:
    return json.dumps(_walk(json.loads(line)), ensure_ascii=False)


def main() -> None:
    for line in sys.stdin:
        if line.strip():
            print(redact_line(line))


if __name__ == "__main__":
    main()
