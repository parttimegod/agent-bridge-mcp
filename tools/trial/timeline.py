"""Compact timeline of a Claude Code transcript: python timeline.py FILE [skip_lines]"""
import json
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
path = sys.argv[1]
skip = int(sys.argv[2]) if len(sys.argv) > 2 else 0
W = 260


def short(v, n=W):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n] + "…"


with open(path, encoding="utf-8") as fh:
    lines = fh.readlines()
for no, line in enumerate(lines[skip:], start=skip):
    try:
        e = json.loads(line)
    except ValueError:
        continue
    t = (e.get("timestamp") or "")[11:19]
    msg = e.get("message") or {}
    content = msg.get("content")
    if e.get("type") == "assistant" and isinstance(content, list):
        for c in content:
            if c.get("type") == "text" and c["text"].strip():
                print(f"{no} {t} SAY {short(c['text'], 400)}")
            elif c.get("type") == "tool_use":
                name = c["name"].replace("mcp__agent-bridge__", "bridge:").replace("mcp__ccd_turn__", "")
                inp = c.get("input") or {}
                if name in ("update_plan", "ToolSearch"):
                    continue
                print(f"{no} {t} CALL {name} {short(inp)}")
    elif e.get("type") == "user" and isinstance(content, list):
        for c in content:
            if c.get("type") == "tool_result":
                body = c.get("content")
                if isinstance(body, list):
                    body = " ".join(x.get("text", "") for x in body if isinstance(x, dict))
                print(f"{no} {t}   -> {short(body or '', 300)}")
print(f"[lines: {len(lines)}]")
