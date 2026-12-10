"""Wait until a transcript gets a tool call matching a pattern, or a timeout; then exit.

usage: python wait_event.py [--with-input] FILE START_LINE REGEX MAX_SECONDS
By default REGEX is matched against the tool name. With --with-input it is matched against
"NAME INPUT_JSON": the name without the "mcp__agent-bridge__" prefix, a space, then the input as JSON.
Prints the matching line number and the transcript length, so the caller can print the timeline.
"""
import json
import re
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
args = [a for a in sys.argv[1:] if a != "--with-input"]
with_input = len(args) != len(sys.argv) - 1
path, start, pattern, limit = args[0], int(args[1]), re.compile(args[2]), float(args[3])
deadline = time.time() + limit
seen = start
while time.time() < deadline:
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    for no in range(seen, len(lines)):
        try:
            e = json.loads(lines[no])
        except ValueError:
            continue
        content = (e.get("message") or {}).get("content")
        if e.get("type") != "assistant" or not isinstance(content, list):
            continue
        for c in content:
            if c.get("type") != "tool_use":
                continue
            subject = c["name"]
            if with_input:
                subject = (subject.replace("mcp__agent-bridge__", "", 1) + " "
                           + json.dumps(c.get("input"), ensure_ascii=False))
            if pattern.search(subject):
                print(f"match line {no}: {c['name']} (transcript {len(lines)} lines)")
                sys.exit(0)
    seen = len(lines)
    time.sleep(5)
print(f"timeout after {limit:.0f}s (transcript {seen} lines)")
