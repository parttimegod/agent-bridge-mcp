"""Token, wall-time and agent-bridge call totals for a Claude Code session and its subagents.

usage: python cost.py <transcript.jsonl | session-uuid> [--since ISO] [--until ISO] [--json]
A bare uuid is looked up as <config>/projects/*/<uuid>.jsonl, for CLAUDE_CONFIG_DIR and every
~/.claude*/projects folder. Subagent transcripts are the *.jsonl files under the session folder
next to the transcript (<uuid>/subagents/).
Each API message is counted once, by message.id, even when it spans several lines; when its lines
disagree, each field takes the largest value seen. Usage lines with a non-string id or non-integer
counts are skipped and counted.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

PREFIX = "mcp__agent-bridge__"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
FIELDS = ("input", "cache_write", "cache_read", "output")
USAGE_KEYS = {"input": "input_tokens", "cache_write": "cache_creation_input_tokens",
              "cache_read": "cache_read_input_tokens", "output": "output_tokens"}


class UsageError(Exception):
    pass


def parse_ts(text):
    """ISO-8601 text to an aware datetime; a timestamp without a zone is taken as UTC."""
    s = text.strip()
    if s[-1:] in ("Z", "z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_arg_ts(text):
    try:
        return parse_ts(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {text}")


def claude_roots(env=None, home=None):
    """Projects folders to search for a session uuid: CLAUDE_CONFIG_DIR first, then ~/.claude*/projects."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    cands = []
    if env.get("CLAUDE_CONFIG_DIR"):
        cands.append(Path(env["CLAUDE_CONFIG_DIR"]).expanduser() / "projects")
    cands += [d / "projects" for d in sorted(home.glob(".claude*")) if d.is_dir()]
    roots, seen = [], set()
    for c in cands:
        key = c.resolve()
        if key not in seen:
            seen.add(key)
            roots.append(c)
    return roots


def find_transcript(arg, roots=None):
    """A transcript path, or a session uuid looked up under the given projects folders."""
    path = Path(arg).expanduser()
    if path.is_file():
        return path
    if UUID_RE.fullmatch(arg):
        roots = claude_roots() if roots is None else roots
        hits = set()
        for root in roots:
            if root.is_dir():
                hits.update(root.glob(f"*/{arg}.jsonl"))
        hits = sorted(hits)
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise UsageError(f"no transcript for session {arg} under " + ", ".join(map(str, roots)))
        raise UsageError(f"session {arg} is in several folders: " + ", ".join(map(str, hits)))
    raise UsageError(f"not a transcript file or session uuid: {arg}")


def read_records(path):
    """Parsed JSON objects of a transcript; lines that do not parse are skipped."""
    records = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                records.append(e)
    return records


def line_time(e):
    raw = e.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        return parse_ts(raw)
    except ValueError:
        return None


def parse_usage(usage):
    """Per-field counts from a usage dict; a missing or null count is 0. None if a count is not an integer."""
    vals = {}
    for f, raw in USAGE_KEYS.items():
        v = usage.get(raw)
        if v is None:
            v = 0
        if type(v) is not int:
            return None
        vals[f] = v
    return vals


def empty():
    return {**{f: 0 for f in FIELDS}, "msgs": 0}


def add_into(dst, src):
    for k in (*FIELDS, "msgs"):
        dst[k] += src[k]


def combine(*groups):
    total = empty()
    for group in groups:
        for t in group.values():
            add_into(total, t)
    return total


class Scan:
    """Running state shared by the session transcript and its subagent transcripts."""

    def __init__(self, since=None, until=None):
        self.since, self.until = since, until
        self.first = self.last = None
        self.messages = {}  # message.id -> {"group", "model", "vals"}
        self.skipped = 0
        self.seen_calls = set()
        self.bridge = {}

    def keep(self, ts):
        if self.since is None and self.until is None:
            return True
        if ts is None:
            return False
        return (self.since is None or ts >= self.since) and (self.until is None or ts <= self.until)

    def feed(self, path, group):
        """Fold one transcript into the scan; group is "session" or "subagents"."""
        for no, e in enumerate(read_records(path)):
            ts = line_time(e)
            if not self.keep(ts):
                continue
            if ts is not None:
                self.first = ts if self.first is None or ts < self.first else self.first
                self.last = ts if self.last is None or ts > self.last else self.last
            if e.get("type") != "assistant":
                continue
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            usage = msg.get("usage")
            if isinstance(usage, dict):
                mid = msg.get("id")
                vals = parse_usage(usage)
                if not isinstance(mid, str) or not mid or vals is None:
                    self.skipped += 1
                elif mid not in self.messages:
                    self.messages[mid] = {"group": group, "model": str(msg.get("model") or "unknown"), "vals": vals}
                else:
                    kept = self.messages[mid]["vals"]
                    for f in FIELDS:
                        kept[f] = max(kept[f], vals[f])
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for idx, c in enumerate(content):
                if not isinstance(c, dict) or c.get("type") != "tool_use":
                    continue
                name = str(c.get("name") or "")
                if not name.startswith(PREFIX):
                    continue
                cid = c.get("id")
                key = cid if isinstance(cid, str) and cid else f"{path}#{no}.{idx}"
                if key in self.seen_calls:
                    continue
                self.seen_calls.add(key)
                tool = name[len(PREFIX):]
                self.bridge[tool] = self.bridge.get(tool, 0) + 1

    def models(self):
        """(session, subagents): model name -> totals for each group."""
        groups = {"session": {}, "subagents": {}}
        for rec in self.messages.values():
            t = groups[rec["group"]].setdefault(rec["model"], empty())
            for f in FIELDS:
                t[f] += rec["vals"][f]
            t["msgs"] += 1
        return groups["session"], groups["subagents"]


def iso(dt):
    return None if dt is None else dt.astimezone(timezone.utc).isoformat()


def build_report(path, since=None, until=None):
    scan = Scan(since, until)
    scan.feed(path, "session")
    folder = path.with_suffix("")
    subs = sorted(folder.rglob("*.jsonl")) if folder.is_dir() else []
    for sub in subs:
        scan.feed(sub, "subagents")
    session, subagents = scan.models()
    wall = None
    if scan.first is not None and scan.last is not None:
        wall = round((scan.last - scan.first).total_seconds() / 60, 1)
    bridge = dict(sorted(scan.bridge.items(), key=lambda kv: (-kv[1], kv[0])))
    return {
        "session": path.stem,
        "start": iso(scan.first),
        "end": iso(scan.last),
        "wall_minutes": wall,
        "models": session,
        "subagents": {"files": len(subs), "models": subagents},
        "total": combine(session, subagents),
        "bridge_calls": {"total": sum(bridge.values()), "by_tool": bridge},
        "skipped": scan.skipped,
    }


def human(n):
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k"
    return f"{n / 1_000_000:.1f}M"


def table_row(label, t):
    return (label, *(human(t[f]) for f in FIELDS), str(t["msgs"]))


def render(r):
    if r["start"]:
        s = datetime.fromisoformat(r["start"]).astimezone()
        e = datetime.fromisoformat(r["end"]).astimezone()
        end = e.strftime("%H:%M:%S") if e.date() == s.date() else e.strftime("%Y-%m-%d %H:%M:%S")
        head = (f"session {r['session'][:8]} {s.strftime('%Y-%m-%d %H:%M:%S')}-{end} "
                f"({r['wall_minutes']:.1f} min)")
    else:
        head = f"session {r['session'][:8]} (no timestamps)"
    rows = [("model", *FIELDS, "msgs")]
    rows += [table_row(m, t) for m, t in sorted(r["models"].items())]
    if r["subagents"]["files"]:
        n = r["subagents"]["files"]
        rows.append((f"subagents: {n} " + ("file" if n == 1 else "files"), "", "", "", "", ""))
        rows += [table_row("  " + m, t) for m, t in sorted(r["subagents"]["models"].items())]
    rows.append(table_row("total", r["total"]))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    out = [head]
    for row in rows:
        cells = [row[0].ljust(widths[0])] + [c.rjust(w) for c, w in zip(row[1:], widths[1:])]
        out.append("  ".join(cells).rstrip())
    bc = r["bridge_calls"]
    detail = ", ".join(f"{k} {v}" for k, v in bc["by_tool"].items())
    out.append(f"bridge calls: {bc['total']}" + (f" ({detail})" if detail else ""))
    if r["skipped"]:
        out.append(f"skipped: {r['skipped']} usage lines with a non-string message.id or non-integer counts")
    return "\n".join(out)


def main(argv=None, projects=None):
    ap = argparse.ArgumentParser(description="Totals for a Claude Code session and its subagents.")
    ap.add_argument("transcript", help="transcript .jsonl path or session uuid")
    ap.add_argument("--since", type=parse_arg_ts, metavar="ISO", help="keep lines at or after this time")
    ap.add_argument("--until", type=parse_arg_ts, metavar="ISO", help="keep lines at or before this time")
    ap.add_argument("--json", action="store_true", help="print the numbers as one JSON object")
    args = ap.parse_args(argv)
    try:
        path = find_transcript(args.transcript, None if projects is None else [projects])
    except UsageError as err:
        print(f"cost.py: {err}", file=sys.stderr)
        return 2
    report = build_report(path, args.since, args.until)
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
