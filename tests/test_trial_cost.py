import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "trial"))
import cost  # noqa: E402

SID = "389387b5-1111-2222-3333-444455556666"
SID_PRO = "aaaaaaaa-1111-2222-3333-444455556666"
SID_CUSTOM = "bbbbbbbb-1111-2222-3333-444455556666"
T0 = "2026-12-07T10:00:00.000Z"
T1 = "2026-12-07T10:01:00.000Z"
T1B = "2026-12-07T10:01:01.000Z"
T3 = "2026-12-07T10:03:00.000Z"
T5 = "2026-12-07T10:05:00.000Z"


def usage(i, cw, cr, o):
    return {"input_tokens": i, "cache_creation_input_tokens": cw,
            "cache_read_input_tokens": cr, "output_tokens": o}


def bridge(tid, tool):
    return {"type": "tool_use", "id": tid, "name": "mcp__agent-bridge__" + tool, "input": {}}


def assistant(mid, model, ts, use, content):
    e = {"type": "assistant", "message": {"id": mid, "model": model, "usage": use, "content": content}}
    if ts is not None:
        e["timestamp"] = ts
    return e


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in records:
            fh.write(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False))
            fh.write("\n")


OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


class TrialCostTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "projects"
        self.proj = self.root / "-proj"
        self.transcript = self.proj / f"{SID}.jsonl"
        write_jsonl(self.transcript, [
            {"type": "user", "timestamp": T0, "message": {"role": "user", "content": "hi"}},
            assistant("m1", OPUS, T1, usage(100, 1000, 5000, 50), [
                {"type": "text", "text": "checking"}, bridge("t1", "check_agent_job")]),
            # Second line of the same API message: usage must not be counted twice.
            assistant("m1", OPUS, T1B, usage(100, 1000, 5000, 50), [bridge("t2", "plan_dispatch")]),
            assistant("m2", OPUS, T5, usage(10, 0, 2000, 20), [
                {"type": "tool_use", "id": "t3", "name": "Read", "input": {}}]),
            "{not json",
        ])
        sub = self.proj / SID / "subagents" / "agent-a.jsonl"
        write_jsonl(sub, [
            assistant("m3", SONNET, T3, usage(7, 300, 3000, 30), [bridge("s1", "check_agent_job")]),
            # Same tool_use id repeated on a second line: counted once.
            assistant("m3", SONNET, T3, usage(7, 300, 3000, 30), [bridge("s1", "check_agent_job")]),
            assistant("m4", SONNET, None, usage(1, 0, 100, 5), []),
        ])

    def tearDown(self):
        self._tmp.cleanup()

    def report(self, path=None, since=None, until=None):
        return cost.build_report(path or self.transcript, since, until)

    def test_totals_count_each_message_once(self):
        r = self.report()
        self.assertEqual(r["models"][OPUS],
                         {"input": 110, "cache_write": 1000, "cache_read": 7000, "output": 70, "msgs": 2})
        self.assertEqual(r["subagents"]["models"][SONNET],
                         {"input": 8, "cache_write": 300, "cache_read": 3100, "output": 35, "msgs": 2})
        self.assertEqual(r["subagents"]["files"], 1)
        self.assertEqual(r["total"],
                         {"input": 118, "cache_write": 1300, "cache_read": 10100, "output": 105, "msgs": 4})

    def test_duplicate_message_lines_take_per_field_max(self):
        path = self.proj / "split.jsonl"
        write_jsonl(path, [
            # Partial first line, cumulative last line: the larger value of each field wins.
            assistant("s1", OPUS, T1, usage(100, 0, 0, 4), []),
            assistant("s1", OPUS, T1B, usage(100, 1000, 5000, 250), []),
            # Larger line first, smaller line after: the max still wins.
            assistant("s2", OPUS, T1, usage(50, 0, 0, 9), []),
            assistant("s2", OPUS, T1B, usage(0, 0, 0, 3), []),
        ])
        r = cost.build_report(path)
        self.assertEqual(r["models"][OPUS],
                         {"input": 150, "cache_write": 1000, "cache_read": 5000, "output": 259, "msgs": 2})

    def test_malformed_usage_lines_are_skipped_and_counted(self):
        path = self.proj / "bad.jsonl"
        write_jsonl(path, [
            assistant("ok1", OPUS, T1, usage(1, 0, 0, 1), []),
            # Non-string ids (dict, list), an empty id, and non-integer counts (string, float).
            {"type": "assistant", "timestamp": T1, "message": {
                "id": {"x": 1}, "model": OPUS, "usage": usage(1, 0, 0, 1),
                "content": [bridge("b1", "plan_dispatch")]}},
            {"type": "assistant", "message": {"id": ["m1"], "model": OPUS, "usage": usage(1, 0, 0, 1), "content": []}},
            assistant("", OPUS, T1, usage(1, 0, 0, 1), []),
            assistant("bad-int", OPUS, T1, {"input_tokens": "bad", "cache_creation_input_tokens": 0,
                                            "cache_read_input_tokens": 0, "output_tokens": 1}, []),
            assistant("bad-float", OPUS, T1, {"input_tokens": 1, "cache_creation_input_tokens": 0,
                                              "cache_read_input_tokens": 0, "output_tokens": 12.5}, []),
        ])
        r = cost.build_report(path)
        self.assertEqual(r["models"], {OPUS: {"input": 1, "cache_write": 0, "cache_read": 0, "output": 1, "msgs": 1}})
        self.assertEqual(r["skipped"], 5)
        self.assertEqual(r["bridge_calls"], {"total": 1, "by_tool": {"plan_dispatch": 1}})
        self.assertIn("skipped: 5", cost.render(r))

    def test_bridge_calls_by_tool_without_prefix(self):
        r = self.report()
        self.assertEqual(r["bridge_calls"], {"total": 3, "by_tool": {"check_agent_job": 2, "plan_dispatch": 1}})

    def test_wall_time_spans_session_and_subagents(self):
        r = self.report()
        self.assertEqual(r["start"], "2026-12-07T10:00:00+00:00")
        self.assertEqual(r["end"], "2026-12-07T10:05:00+00:00")
        self.assertEqual(r["wall_minutes"], 5.0)

    def test_since_until_window(self):
        r = self.report(since=cost.parse_arg_ts("2026-12-07T10:02:00Z"),
                        until=cost.parse_arg_ts("2026-12-07T10:04:00Z"))
        self.assertEqual(r["models"], {})
        self.assertEqual(r["subagents"]["models"][SONNET],
                         {"input": 7, "cache_write": 300, "cache_read": 3000, "output": 30, "msgs": 1})
        self.assertEqual(r["bridge_calls"], {"total": 1, "by_tool": {"check_agent_job": 1}})
        self.assertEqual(r["wall_minutes"], 0.0)

    def test_session_uuid_lookup_and_json_matches_report(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cost.main([SID, "--json"], projects=self.root)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue()), json.loads(json.dumps(self.report(), ensure_ascii=False)))

    def test_unknown_or_ambiguous_session_is_an_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cost.main(["00000000-0000-0000-0000-000000000000"], projects=self.root), 2)
            self.assertEqual(cost.main(["not-a-session"], projects=self.root), 2)
            other = self.root / "-other"
            write_jsonl(other / f"{SID}.jsonl", [])
            self.assertEqual(cost.main([SID], projects=self.root), 2)
        self.assertIn("several folders", err.getvalue())

    def test_claude_roots_include_config_dir_and_profile_dirs(self):
        home = Path(self._tmp.name) / "home"
        custom = Path(self._tmp.name) / "custom"
        (home / ".claude" / "projects").mkdir(parents=True)
        (home / ".claude-pro" / "projects").mkdir(parents=True)
        (home / ".claude.json").write_text("{}", encoding="utf-8")  # a file, not a config folder
        roots = cost.claude_roots(env={"CLAUDE_CONFIG_DIR": str(custom)}, home=home)
        self.assertIn(custom / "projects", roots)
        self.assertIn(home / ".claude" / "projects", roots)
        self.assertIn(home / ".claude-pro" / "projects", roots)
        self.assertEqual(len(roots), len(set(roots)))

    def test_bare_uuid_found_under_config_dir_and_profile_dir(self):
        home = Path(self._tmp.name) / "home"
        custom = Path(self._tmp.name) / "custom"
        pro_file = home / ".claude-pro" / "projects" / "-p" / f"{SID_PRO}.jsonl"
        custom_file = custom / "projects" / "-q" / f"{SID_CUSTOM}.jsonl"
        write_jsonl(pro_file, [])
        write_jsonl(custom_file, [])
        roots = cost.claude_roots(env={"CLAUDE_CONFIG_DIR": str(custom)}, home=home)
        self.assertEqual(cost.find_transcript(SID_PRO, roots), pro_file)
        self.assertEqual(cost.find_transcript(SID_CUSTOM, roots), custom_file)
        with self.assertRaises(cost.UsageError):
            cost.find_transcript("cccccccc-1111-2222-3333-444455556666", roots)

    def test_text_output(self):
        text = cost.render(self.report())
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("session 389387b5 2026-12-07 "))
        self.assertIn("(5.0 min)", lines[0])
        self.assertIn(OPUS, text)
        self.assertIn("subagents: 1 file", text)
        self.assertEqual(lines[-1], "bridge calls: 3 (check_agent_job 2, plan_dispatch 1)")

    def test_human_units(self):
        self.assertEqual(cost.human(999), "999")
        self.assertEqual(cost.human(1200), "1.2k")
        self.assertEqual(cost.human(210400), "210.4k")
        self.assertEqual(cost.human(5_100_000), "5.1M")

    def test_timestamps(self):
        self.assertEqual(cost.parse_ts("2026-12-07T10:00:00Z"),
                         datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(cost.parse_ts("2026-12-07T10:00:00"),
                         datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
