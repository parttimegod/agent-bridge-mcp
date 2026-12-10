from __future__ import annotations

import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import budget

NOW = datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc).timestamp()
H = 3600


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


AGY = {"command": {"data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "name": "w", "window": "weekly", "remaining_fraction": 0.9693, "reset_time": "2026-11-25T20:03:30Z"},
        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9074, "reset_time": "2026-11-19T01:03:30Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": "2026-11-25T22:48:52Z"},
        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": "2026-11-19T03:48:52Z"}]},
    {"name": "Gemini 4 Argon", "buckets": [
        {"id": "gemini-argon-wtu-weekly", "window": "weekly", "remaining_fraction": 0.954, "reset_time": "2026-11-25T15:02:02Z"}]},
]}}}

CODEX = {"rateLimits": {"limitId": "codex",
                        "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1795050214},
                        "secondary": {"usedPercent": 41, "windowDurationMins": 10080, "resetsAt": 1795541218},
                        "planType": "plus"}, "ordinaryUsageAllowed": False}

CLAUDE_TEXT = ("Current session: 21% used · resets Nov 19, 3:59am (Europe/Istanbul)\n"
               "Current week (all models): 7% used · resets Nov 25, 1:59am (Europe/Istanbul)\n"
               "Current week (Opus): 3% used · resets Nov 25, 1:59am (Europe/Istanbul)\nExtra usage: off")

OWN = ('[{"label": "5-hour limit", "percentUsed": 46, "resetsAt": "2026-11-19T00:30:00.013Z"},'
       '{"label": "Weekly · all models", "percentUsed": 20, "resetsAt": "2026-11-19T21:00:00.013Z"},'
       '{"label": "Weekly · Fable", "percentUsed": 39, "resetsAt": "2026-11-19T21:00:00.014Z"}]')


def b(window, left, reset_in, **kw):
    return budget._bucket("x", kw.pop("group", None), "id", "l", window, left,
                          None if reset_in is None else NOW + reset_in, **kw)


def level(bucket):
    return budget.score_bucket(bucket, NOW)["level"]


class Parsers(unittest.TestCase):
    def test_antigravity(self):
        out = budget.parse_antigravity(AGY)
        self.assertEqual(len(out), 5)
        self.assertEqual({x["group"] for x in out}, {"gemini", "third_party", "argon"})
        g5 = next(x for x in out if x["id"] == "gemini-5h")
        self.assertEqual((g5["window_minutes"], g5["left"]), (300, 0.9074))
        self.assertEqual(g5["resets_at"], ts("2026-11-19T01:03:30Z"))
        self.assertEqual(budget.parse_antigravity(json.dumps(AGY)), out)

    def test_codex(self):
        out = budget.parse_codex(CODEX)
        self.assertEqual([x["window_minutes"] for x in out], [300, 10080])
        self.assertAlmostEqual(out[1]["left"], 0.59)
        self.assertEqual([x["blocked_by_provider"] for x in out], [True, False])
        allowed = json.loads(json.dumps(CODEX))
        allowed["ordinaryUsageAllowed"] = True
        self.assertFalse(any(x["blocked_by_provider"] for x in budget.parse_codex(allowed)))
        inner = json.loads(json.dumps(CODEX))
        inner["rateLimits"]["ordinaryUsageAllowed"] = False
        del inner["ordinaryUsageAllowed"]
        self.assertTrue(budget.parse_codex(inner)[0]["blocked_by_provider"])
        inner["rateLimits"]["primary"] = None
        self.assertEqual(len(budget.parse_codex(inner)), 1)

    def test_claude(self):
        out = budget.parse_claude_usage(CLAUDE_TEXT, ts("2026-11-18T12:00:00Z"))
        self.assertEqual(len(out), 3)
        self.assertEqual([x["window_minutes"] for x in out], [300, 10080, 10080])
        self.assertEqual([x["group"] for x in out], [None, None, "opus"])
        self.assertAlmostEqual(out[0]["left"], 0.79)
        self.assertIsNotNone(out[0]["resets_at"])

    def test_own(self):
        out = budget.parse_own_usage(OWN)
        self.assertEqual([(x["window_minutes"], x["group"]) for x in out],
                         [(300, None), (10080, None), (10080, "fable")])
        self.assertAlmostEqual(out[0]["left"], 0.54)

    def test_malformed(self):
        for bad in (None, "", "garbage", 5, [], {}, {"command": {}}, "[1,2]", [None], {"rateLimits": None}):
            for fn in (budget.parse_antigravity, budget.parse_codex, budget.parse_own_usage):
                self.assertEqual(fn(bad), [], (fn.__name__, bad))
            self.assertEqual(budget.parse_claude_usage(bad, NOW), [])
        self.assertEqual(budget.parse_codex({"rateLimits": {"primary": {"usedPercent": "x"}}}), [])

    def test_claude_reset_year_change(self):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc).timestamp()
        got = budget._parse_reset_text("Jan 2, 3:00am (UTC)", now)
        self.assertEqual(got, datetime(2027, 1, 2, 3, 0, tzinfo=timezone.utc).timestamp())
        now = datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc).timestamp()
        got = budget._parse_reset_text("Nov 19, 3:59am (UTC)", now)
        self.assertEqual(got, datetime(2027, 11, 19, 3, 59, tzinfo=timezone.utc).timestamp())

    def test_claude_reset_unknown_zone_uses_local(self):
        now = datetime(2026, 11, 18, 12, 0).timestamp()
        got = budget._parse_reset_text("Nov 19, 3:59am (Mars/Olympus)", now)
        self.assertEqual(got, datetime(2026, 11, 19, 3, 59).timestamp())

    def test_claude_reset_unparseable_keeps_percent(self):
        out = budget.parse_claude_usage("Current session: 50% used · resets soonish", NOW)
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0]["resets_at"])
        self.assertAlmostEqual(out[0]["left"], 0.5)


class Scoring(unittest.TestCase):
    def test_blocked_edges(self):
        self.assertEqual(level(b(300, 0.02, 2 * H)), "blocked")
        self.assertNotEqual(level(b(300, 0.021, 2 * H)), "blocked")
        self.assertEqual(level(b(10080, 0.9, 5 * 86400, blocked=True)), "blocked")

    def test_weekly_spend_near_reset(self):
        self.assertEqual(level(b(10080, 0.5, 20 * H)), "spend")
        self.assertEqual(level(b(10080, 0.20, 24 * H)), "spend")
        self.assertNotEqual(level(b(10080, 0.19, 24 * H)), "spend")
        self.assertEqual(level(b(10080, 0.19, 24 * H)), "normal")  # pace 1.33, rule 2 needs left >= 0.20
        self.assertEqual(level(b(10080, 0.19, 24 * H + 60)), "normal")

    def test_5h_save(self):
        self.assertEqual(level(b(300, 0.14, 31 * 60)), "save")
        self.assertEqual(level(b(300, 0.10, 30 * 60)), "normal")

    def test_pace_spend(self):
        week = 7 * 86400
        # time fraction 0.5, left 0.75 -> pace 1.5
        self.assertEqual(level(b(10080, 0.75, week / 2)), "spend")
        self.assertEqual(level(b(10080, 0.74, week / 2)), "normal")
        # left below 0.15 never spends on pace: 5h, 0.14 left, 20 min to reset
        self.assertEqual(level(b(300, 0.14, 20 * 60)), "normal")

    def test_pace_save(self):
        week = 7 * 86400
        # time fraction 0.5 -> pace < 0.7 when left < 0.35
        self.assertEqual(level(b(10080, 0.34, week / 2)), "save")
        self.assertEqual(level(b(10080, 0.35, week / 2)), "normal")
        # time fraction must exceed 0.15
        self.assertEqual(level(b(10080, 0.10, week * 0.15)), "normal")
        self.assertEqual(level(b(10080, 0.10, week * 0.16)), "save")

    def test_unknown_reset_and_pace(self):
        s = budget.score_bucket(b(10080, 0.5, None), NOW)
        self.assertIsNone(s["pace"])
        self.assertEqual(s["level"], "normal")
        self.assertIsNone(budget.score_bucket(b(10080, 0.5, -10), NOW)["pace"])

    def test_use_up_rate(self):
        s = budget.score_bucket(b(10080, 0.5, 10 * H), NOW)
        self.assertEqual(s["use_up_pct_per_hour"], 5.0)
        self.assertNotIn("use_up_pct_per_hour", budget.score_bucket(b(300, 0.5, H), NOW))


def snap(buckets, at=NOW):
    return {"ok": True, "buckets": buckets, "read_at": at}


class Departments(unittest.TestCase):
    def test_codex_until_is_blocked_bucket_reset(self):
        r = budget.build_report({"codex": snap(budget.parse_codex(CODEX), 1795040000)}, None, 1795040000, {})
        self.assertEqual(r["departments"]["codex"]["until"], budget._iso(1795050214))

    def test_save_when_5h_save(self):
        bs = [b(300, 0.10, 2 * H), b(10080, 0.9, 6 * 86400)]
        bs = [dict(x, group=None) for x in bs]
        d = budget._department("claude", bs, NOW, budget._cfg({}), {})
        self.assertEqual((d["level"], d["until"]), ("save", budget._iso(NOW + 2 * H)))

    def test_weekly_level_used_otherwise(self):
        d = budget._department("claude", [b(300, 0.9, 2 * H), b(10080, 0.5, 20 * H)], NOW, budget._cfg({}), {})
        self.assertEqual(d["level"], "spend")

    def test_blocked_beats_save(self):
        d = budget._department("claude", [b(300, 0.0, H), b(10080, 0.05, 3 * 86400)], NOW, budget._cfg({}), {})
        self.assertEqual(d["level"], "blocked")
        self.assertEqual(d["until"], budget._iso(NOW + H))

    def test_max_models_separate(self):
        own = budget.parse_own_usage(OWN)
        r = budget.build_report({}, own, NOW, {})
        m = r["departments"]["max"]
        self.assertEqual(set(m["models"]), {"fable"})
        self.assertEqual(m["level"], "spend")  # weekly all-models resets in 21h with 80% left
        # a blocked model bucket does not block max
        own[2]["left"] = 0.0
        m = budget.build_report({}, own, NOW, {})["departments"]["max"]
        self.assertEqual((m["level"], m["models"]["fable"]), ("spend", "blocked"))
        self.assertNotIn("max", budget.build_report({}, None, NOW, {})["departments"])

    def test_unknown_never_blocks_and_order(self):
        snaps = {"codex": {"ok": False, "error": "boom", "checked_at": NOW},
                 "antigravity": snap(budget.parse_antigravity(AGY), NOW - 1000)}  # stale
        r = budget.build_report(snaps, budget.parse_own_usage(OWN), NOW, {})
        for n in ("codex", "antigravity", "claude"):
            self.assertEqual(r["departments"][n]["level"], "unknown")
        self.assertIn("boom", r["departments"]["codex"]["why"])
        self.assertEqual(r["order"][0], "max")
        self.assertEqual(sorted(r["order"][1:]), ["antigravity", "claude", "codex"])

    def test_order_by_level_then_pace(self):
        week = 7 * 86400
        snaps = {"codex": snap([b(10080, 0.9, week / 2)]),         # pace 1.8 spend
                 "claude": snap([b(10080, 0.5, week / 2)]),        # pace 1.0 normal
                 "antigravity": snap(budget.parse_antigravity(AGY))}
        for k in snaps:
            for x in snaps[k]["buckets"]:
                x["department"] = k
        snaps["claude"]["buckets"].append(b(300, 0.1, 2 * H))      # 5h save
        r = budget.build_report(snaps, None, NOW, {})
        self.assertEqual(r["order"], ["codex", "antigravity", "claude"])

    def test_why_line(self):
        d = budget._department("codex", [b(300, 0.0, 4 * H), b(10080, 0.59, 5.7 * 86400)], NOW, budget._cfg({}), {})
        self.assertRegex(d["why"], r"^5h 0% left until \d\d:\d\d; weekly 59% left, resets in 5d 16h, pace 0\.\d\d$")


class AntigravityPicks(unittest.TestCase):
    def levels(self, **g):
        return {"gemini": "normal", "argon": "normal", "third_party": "normal", **g}

    def pick(self, levels, tiers=None):
        cfg = {"antigravity_tiers": tiers} if tiers is not None else {}
        return budget.pick_antigravity(levels, cfg)

    def test_defaults_all_normal(self):
        p = self.pick(self.levels())
        self.assertEqual(p, {"strong": "gemini-4-argon-high", "team_head": "gemini-4-argon-high",
                             "single": "gemini-4-hydrogen-high", "team_worker": "gemini-4-hydrogen-high"})

    def test_argon_save_with_strong_model(self):
        p = self.pick(self.levels(argon="save"), {"strong": "gemini-4-neon-high"})
        self.assertEqual(p["strong"], "gemini-4-neon-high")
        self.assertEqual(p["team_head"], "gemini-4-neon-high")
        self.assertEqual(p["single"], "gemini-4-hydrogen-high")

    def test_argon_save_without_strong_model(self):
        p = self.pick(self.levels(argon="save"))
        self.assertEqual(p["strong"], "gemini-4-argon-high")

    def test_argon_blocked_goes_standard(self):
        p = self.pick(self.levels(argon="blocked"))
        self.assertEqual(p["strong"], "gemini-4-hydrogen-high")

    def test_gemini_blocked(self):
        p = self.pick(self.levels(gemini="blocked"))
        self.assertEqual(p["single"], "gemini-4-argon-high")
        self.assertEqual(p["team_worker"], "gemini-4-hydrogen-high")
        self.assertEqual(p["strong"], "gemini-4-argon-high")

    def test_unmatched_model_has_no_opinion(self):
        p = self.pick(self.levels(gemini="blocked"), {"standard": "mystery-model"})
        self.assertEqual(p["single"], "mystery-model")

    def test_department_level_follows_standard_group(self):
        bs = budget.parse_antigravity(AGY)
        for x in bs:
            if x["group"] == "gemini":
                x["left"] = 0.0
        d = budget.build_report({"antigravity": snap(bs)}, None, NOW, {})["departments"]["antigravity"]
        self.assertEqual(d["groups"]["gemini"], "blocked")
        self.assertNotEqual(d["level"], "blocked")
        self.assertEqual(d["pick"]["single"], "gemini-4-argon-high")

    def test_report_names_model_groups_for_quota_by_model(self):
        d = budget.build_report({"antigravity": snap(budget.parse_antigravity(AGY))}, None, NOW, {})[
            "departments"]["antigravity"]
        self.assertEqual(d["model_groups"], budget.DEFAULT_GROUPS)
        self.assertEqual(budget.model_group("gemini-4-hydrogen-high"), "gemini")
        self.assertEqual(budget.model_group("claude-sonnet-x"), "third_party")
        self.assertIsNone(budget.model_group(""))
        self.assertEqual(budget.model_group("my-hydrogen", {"hydrogen": "custom"}), "custom")

    def test_pick_skips_models_the_cli_does_not_offer(self):
        offered = ["gemini-4-neon-high", "gemini-4-hydrogen-high", "gemini-pro-orchestrator-argon"]
        strong = {"strong": "gemini-4-neon-high"}
        self.assertEqual(budget.pick_antigravity(self.levels(), {"antigravity_tiers": strong}, offered),
                         {"strong": "gemini-4-neon-high", "team_head": "gemini-4-neon-high",
                          "single": "gemini-4-hydrogen-high", "team_worker": "gemini-4-hydrogen-high"})
        for levels in (self.levels(), self.levels(argon="blocked"), self.levels(gemini="blocked")):
            for tiers in ({}, strong):
                with self.subTest(levels=levels, tiers=tiers):
                    pick = budget.pick_antigravity(levels, {"antigravity_tiers": tiers}, offered)
                    self.assertTrue(set(pick.values()) <= set(offered), pick)
        # Nothing configured is offered: fall back to a Gemini model the CLI lists.
        odd = {"antigravity_tiers": {"top": "gone-a", "strong": "", "standard": "gone-b"}}
        self.assertEqual(set(budget.pick_antigravity(self.levels(), odd, ["claude-x", "gemini-y"]).values()),
                         {"gemini-y"})
        # An empty list knows nothing, like None.
        self.assertEqual(budget.pick_antigravity(self.levels(), {}, []), budget.pick_antigravity(self.levels(), {}))

    def test_report_picks_follow_the_offered_models(self):
        offered = ["gemini-4-neon-high", "gemini-4-hydrogen-high"]
        fresh = budget.build_report({"antigravity": snap(budget.parse_antigravity(AGY))}, None, NOW, {}, offered)
        empty = budget.build_report({}, None, NOW, {}, offered)
        for report in (fresh, empty):
            self.assertNotIn("gemini-4-argon-high", report["departments"]["antigravity"]["pick"].values())


class Readers(unittest.TestCase):
    def runner(self, stdout, code=0, exc=None):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            if exc:
                raise exc
            return SimpleNamespace(stdout=stdout, returncode=code)
        run.calls = calls
        return run

    def test_antigravity_ok(self):
        run = self.runner(json.dumps(AGY))
        r = budget.read_antigravity(["agy"], {}, runner=run, clock=lambda: 5.0)
        self.assertTrue(r["ok"])
        self.assertEqual((len(r["buckets"]), r["read_at"]), (5, 5.0))
        self.assertEqual(run.calls[0][0], ["agy", "-p", "/quota", "--output-format", "json"])

    def test_claude_ok_and_command(self):
        run = self.runner(json.dumps({"result": CLAUDE_TEXT}))
        r = budget.read_claude(["claude"], {}, "somewhere", runner=run)
        self.assertTrue(r["ok"])
        self.assertEqual(run.calls[0][0], ["claude", "-p", "/usage", "--output-format", "json"])
        self.assertEqual(run.calls[0][1]["cwd"], "somewhere")

    def test_failures_never_raise(self):
        for run in (self.runner("not json"), self.runner("{}"), self.runner("", exc=OSError("gone")),
                    self.runner("", exc=subprocess.TimeoutExpired("x", 1))):
            for r in (budget.read_antigravity(["a"], {}, runner=run),
                      budget.read_claude(["c"], {}, None, runner=run)):
                self.assertFalse(r["ok"])
                self.assertIsInstance(r["error"], str)

    def fake_popen(self, out_lines, hang=False):
        procs = []

        class Proc:
            def __init__(self, argv, **kw):
                self.argv, self.kw = argv, kw
                self.written = io.StringIO()
                self.stdin = SimpleNamespace(write=self.written.write, flush=lambda: None,
                                             close=lambda: setattr(self, "stdin_closed", True))
                self.killed = False
                self.release = threading.Event()
                outer = self

                class Out:
                    def readline(self):
                        for line in out_lines:
                            out_lines.remove(line)
                            return line
                        if hang:
                            outer.release.wait(5)
                        return ""
                self.stdout = Out()

            def kill(self):
                self.killed = True
                self.release.set()
        procs.append(None)

        def popen(argv, **kw):
            p = Proc(argv, **kw)
            popen.proc = p
            return p
        return popen

    def test_codex_ok(self):
        lines = [json.dumps({"method": "note"}) + "\n", "garbage\n",
                 json.dumps({"id": 1, "result": {}}) + "\n",
                 json.dumps({"id": 2, "result": CODEX}) + "\n"]
        popen = self.fake_popen(lines)
        r = budget.read_codex(["codex"], {}, popen=popen)
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["buckets"]), 2)
        p = popen.proc
        self.assertEqual(p.argv, ["codex", "app-server", "--disable", "plugins"])
        sent = [json.loads(x) for x in p.written.getvalue().splitlines()]
        self.assertEqual([m.get("method") for m in sent], ["initialize", "initialized", "account/rateLimits/read"])
        self.assertTrue(p.killed and p.stdin_closed)

    def test_codex_timeout_kills(self):
        popen = self.fake_popen([], hang=True)
        killed = []
        t0 = time.monotonic()
        r = budget.read_codex(["codex"], {}, timeout=0.3, popen=popen, kill=killed.append)
        self.assertFalse(r["ok"])
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(killed, [popen.proc])
        popen.proc.release.set()

    def test_codex_spawn_error(self):
        def popen(*a, **k):
            raise FileNotFoundError("nope")
        self.assertFalse(budget.read_codex(["codex"], {}, popen=popen)["ok"])


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        self.hist = Path(self.tmp.name) / "hist.jsonl"
        self.n = {"a": 0, "b": 0}

    def reader(self, name, ok=True, delay=0.0):
        def read():
            self.n[name] += 1
            time.sleep(delay)
            if not ok:
                return {"ok": False, "error": "dead"}
            return {"ok": True, "buckets": [b(300, 0.5, H)], "read_at": 123.0}
        return read

    def test_cache_vs_force(self):
        rd = {"a": self.reader("a"), "b": self.reader("b")}
        budget.refresh(rd, self.state, self.hist, 1000.0)
        self.assertEqual(self.n, {"a": 1, "b": 1})
        budget.refresh(rd, self.state, self.hist, 1100.0)
        self.assertEqual(self.n, {"a": 1, "b": 1})
        budget.refresh(rd, self.state, self.hist, 1121.0)
        self.assertEqual(self.n, {"a": 2, "b": 2})
        budget.refresh(rd, self.state, self.hist, 1122.0, force=True, only=["a"])
        self.assertEqual(self.n, {"a": 3, "b": 2})
        st = budget.refresh(rd, self.state, self.hist, 1123.0, force=True)
        self.assertEqual(self.n, {"a": 4, "b": 3})
        self.assertEqual(st["a"]["read_at"], 1123.0)

    def test_simultaneous_refresh_reads_once(self):
        rd = {"a": self.reader("a", delay=0.3)}
        t = [threading.Thread(target=budget.refresh, args=(rd, self.state, self.hist, 1000.0)) for _ in range(2)]
        for x in t:
            x.start()
        for x in t:
            x.join()
        self.assertEqual(self.n["a"], 1)

    def test_simultaneous_forced_refresh_reads_once(self):
        rd = {"a": self.reader("a", delay=0.3)}
        t = [threading.Thread(target=budget.refresh, args=(rd, self.state, self.hist, 1000.0),
                              kwargs={"force": True}) for _ in range(2)]
        for x in t:
            x.start()
        for x in t:
            x.join()
        self.assertEqual(self.n["a"], 1)

    def test_hung_reader_blocks_neither_siblings_nor_later_callers(self):
        release = threading.Event()
        self.addCleanup(release.set)
        hang_calls = []

        def hang():
            hang_calls.append(1)
            release.wait(10)
            return {"ok": False, "error": "late"}
        rd = {"a": hang, "b": self.reader("b")}
        worker = threading.Thread(target=budget.refresh, args=(rd, self.state, self.hist, 1000.0), daemon=True)
        worker.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and "b" not in budget._load_raw(self.state):
            time.sleep(0.02)
        self.assertTrue(budget._load_raw(self.state)["b"]["ok"])  # saved while a still hangs
        started = time.monotonic()
        st = budget.refresh(rd, self.state, self.hist, 1500.0, force=True)  # a is skipped, b is read again
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((len(hang_calls), self.n["b"]), (1, 2))
        self.assertNotIn("a", st)
        release.set()
        worker.join(5)
        self.assertFalse(budget._load_raw(self.state)["a"]["ok"])
        self.assertEqual(budget._INFLIGHT, set())

    def test_run_tree_kills_the_process_on_timeout(self):
        import sys
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            budget._run_tree([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1,
                             stdin=subprocess.DEVNULL)
        self.assertLess(time.monotonic() - started, 10)

    def test_run_tree_returns_output(self):
        import sys
        done = budget._run_tree([sys.executable, "-c", "print('hi')"], timeout=10, text=True,
                                stdin=subprocess.DEVNULL, capture_output=True)
        self.assertEqual((done.stdout.strip(), done.returncode), ("hi", 0))

    def test_failed_read_keeps_young_data_only(self):
        budget.refresh({"a": self.reader("a")}, self.state, self.hist, 1000.0)
        st = budget.refresh({"a": self.reader("a", ok=False)}, self.state, self.hist, 1200.0)
        self.assertTrue(st["a"]["ok"])
        self.assertEqual(st["a"]["read_at"], 1000.0)
        self.assertEqual(st["a"]["error"], "dead")
        st = budget.refresh({"a": self.reader("a", ok=False)}, self.state, self.hist, 1950.0)
        self.assertFalse(st["a"]["ok"])

    def test_failing_reader_gives_unknown_and_exception_is_caught(self):
        def boom():
            raise RuntimeError("x")
        st = budget.refresh({"a": boom}, self.state, self.hist, 1000.0)
        self.assertFalse(st["a"]["ok"])
        r = budget.build_report({"codex": st["a"]}, None, 1_700_000_000.0, {})
        self.assertEqual(r["departments"]["codex"]["level"], "unknown")

    def test_load_state_drops_stale(self):
        budget.refresh({"a": self.reader("a"), "b": self.reader("b", ok=False)}, self.state, self.hist, 1000.0)
        self.assertEqual(set(budget.load_state(self.state, 1500.0)), {"a"})
        self.assertEqual(budget.load_state(self.state, 1900.0), {"a": budget.load_state(self.state, 1900.0)["a"]})
        self.assertEqual(budget.load_state(self.state, 1901.0), {})
        self.assertEqual(budget.load_state(Path(self.tmp.name) / "missing.json", 0), {})

    def test_load_state_expires_per_bucket_not_per_snapshot(self):
        def bucket(window, left, resets):
            return {"window_minutes": window, "left": left, "resets_at": resets, "group": None,
                    "blocked_by_provider": False}
        entry = {"ok": True, "read_at": 1_700_000_000.0, "checked_at": 1_700_000_000.0,
                 "buckets": [bucket(300, 0.0, 1_700_000_100.0), bucket(10080, 0.0, 1_700_900_000.0)]}
        Path(self.state).write_text(json.dumps({"a": entry}), encoding="utf-8")
        kept = budget.load_state(self.state, 1_700_000_200.0)["a"]["buckets"]
        self.assertEqual([b["window_minutes"] for b in kept], [10080])
        report = budget.build_report({"codex": budget.load_state(self.state, 1_700_000_200.0)["a"]}, None, 1_700_000_200.0, {})
        self.assertEqual(report["departments"]["codex"]["level"], "blocked")
        only_expired = {"a": {**entry, "buckets": [bucket(300, 0.0, 1_700_000_100.0)]}}
        Path(self.state).write_text(json.dumps(only_expired), encoding="utf-8")
        self.assertEqual(budget.load_state(self.state, 1_700_000_200.0), {})

    def test_history_line(self):
        budget.refresh({"a": self.reader("a"), "b": self.reader("b", ok=False)}, self.state, self.hist, 1000.0)
        rows = [json.loads(x) for x in self.hist.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        by = {r["department"]: r for r in rows}
        self.assertEqual(by["a"]["at"], 1000.0)
        self.assertTrue(by["a"]["ok"])
        self.assertEqual(len(by["a"]["buckets"]), 1)
        self.assertFalse(by["b"]["ok"])
        budget.refresh({"a": self.reader("a")}, self.state, self.hist, 1010.0)  # cache hit: no new line
        self.assertEqual(len(self.hist.read_text().splitlines()), 2)


class Output(unittest.TestCase):
    def test_table(self):
        r = budget.build_report({"antigravity": snap(budget.parse_antigravity(AGY), NOW)}, budget.parse_own_usage(OWN), NOW, {})
        text = budget.format_table(r)
        for word in ("antigravity", "max", "codex", "pick:", "groups:", "models:"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
