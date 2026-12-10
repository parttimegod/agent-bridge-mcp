import unittest
from pathlib import Path

import capabilities as cap
import routing as r
from routing import QuotaView, RoutingConfig, TaskSpec

MANIFEST = Path(__file__).resolve().parent.parent / "departments.json"
DOC = cap.load_manifest(MANIFEST)


def lanes(orch="claude-code"):
    return cap.lanes_for(DOC, orch)


def est(cost=0.05):
    return lambda key, model, size: (cost, cost / 2)


def qv(level="normal", left=0.8, pace=1.0, used=None):
    return QuotaView(level, left, left, pace, used)


def quotas(**over):
    q = {k: qv() for k in ("codex", "claude", "antigravity", "max")}
    q.update(over)
    return q


def task(tid="a", needs=("read",), size="M", writes=False, **kw):
    return TaskSpec(tid, frozenset(needs), size, writes, **kw)


def go(tasks, lns=None, q=None, running=None, e=None, **kw):
    return r.route(tasks, lns or lanes(), q or quotas(), running or {}, e or est(), **kw)


class RoutingTests(unittest.TestCase):
    def test_needs_filter_and_pin(self):
        d = go([task(needs=("edit", "shell"), writes=True)])[0]
        self.assertTrue(d.lane.caps >= {"edit", "shell"})
        d = go([task(pin="antigravity")])[0]
        self.assertEqual(d.lane.department, "antigravity")
        d = go([task(needs=("shell",), pin="antigravity")])[0]
        self.assertIsNone(d.lane)
        d = go([task(writes=True, pin="codex")])[0]
        self.assertEqual(d.lane.mode, "workspace-write")

    def test_private_data_routes_only_to_claude_or_self(self):
        for _ in range(1):
            d = go([task(needs=("private_data",))])[0]
            self.assertIn(d.lane.department, ("claude", "self"))
        d = go([task(needs=("private_data",))], lanes("codex"))[0]
        self.assertEqual(d.lane.department, "claude")

    def test_session_tools_only_self(self):
        d = go([task(needs=("session_tools",))])[0]
        self.assertTrue(d.lane.is_self)

    def test_blocked_and_cooldown_dropped(self):
        q = quotas(codex=qv("blocked"))
        for d in go([task(), task("b")], q=q):
            self.assertNotEqual(d.lane.department, "codex")
        for d in go([task(), task("b")], cooldowns=frozenset({"claude", "antigravity"}),
                    q=quotas(max=qv("blocked"))):
            self.assertEqual(d.lane.department, "codex")

    def test_save_only_when_no_other(self):
        q = quotas(codex=qv("save"), claude=qv("save"), antigravity=qv("save"), max=qv("normal"))
        self.assertTrue(go([task()], q=q)[0].lane.is_self)
        q = quotas(codex=qv("save"), claude=qv("blocked"), antigravity=qv("blocked"),
                   max=qv("blocked"))
        self.assertEqual(go([task()], q=q)[0].lane.department, "codex")

    def test_unknown_quota_ranks_between_normal_and_save(self):
        q = quotas(codex=qv("save"), claude=qv("unknown"), antigravity=qv("normal"), max=qv("blocked"))
        self.assertEqual(go([task()], q=q)[0].lane.department, "antigravity")
        q = quotas(codex=qv("save"), claude=qv("unknown"), antigravity=qv("blocked"), max=qv("blocked"))
        self.assertEqual(go([task()], q=q)[0].lane.department, "claude")
        q = {"codex": qv("save"), "antigravity": qv("blocked"), "max": qv("blocked")}  # claude missing
        self.assertEqual(go([task()], q=q)[0].lane.department, "claude")

    def test_higher_pace_wins(self):
        q = quotas(codex=qv(pace=0.5), claude=qv(pace=0.4), antigravity=qv(pace=2.0), max=qv("blocked"))
        self.assertEqual(go([task()], q=q)[0].lane.department, "antigravity")

    def test_projected_cost_pushes_lane_to_save(self):
        q = quotas(codex=qv(left=0.30, pace=9.0), claude=qv(left=0.9, pace=0.1),
                   antigravity=qv("blocked"), max=qv("blocked"))
        d = go([task()], q=q, e=est(0.2))[0]  # 0.30-0.2 < 0.15 -> rank 3
        self.assertEqual(d.lane.department, "claude")
        d = go([task()], q=q, e=est(0.05))[0]
        self.assertEqual(d.lane.department, "codex")

    def test_parallel_tasks_spread_across_departments(self):
        ds = go([task("a"), task("b"), task("c")], q=quotas(max=qv("blocked")))
        self.assertEqual(len({d.lane.department for d in ds}), 3)

    def test_full_lane_goes_last_and_is_queued(self):
        q = quotas(claude=qv("blocked"), antigravity=qv("blocked"), max=qv("blocked"))
        ds = go([task("a"), task("b"), task("c")], q=q)
        self.assertEqual([d.queued for d in ds], [False, False, True])
        self.assertIn("queued: waits for a free codex slot", ds[2].warnings)
        d = go([task()], q=quotas(max=qv("blocked")), running={"codex": 2, "claude": 2})[0]
        self.assertEqual(d.lane.department, "antigravity")
        self.assertFalse(d.queued)

    def test_urgent_prefers_speed_but_not_save(self):
        q = quotas(max=qv("blocked"), codex=qv(pace=5.0))
        self.assertEqual(go([task()], q=q, urgent=True)[0].lane.department, "antigravity")
        q = quotas(max=qv("blocked"), antigravity=qv("save"), codex=qv(pace=5.0))
        self.assertNotEqual(go([task()], q=q, urgent=True)[0].lane.department, "antigravity")

    def test_max_save_sends_task_to_department_then_self(self):
        d = go([task()], q=quotas(max=qv("save")))[0]
        self.assertFalse(d.lane.is_self)
        self.assertTrue(any(w.startswith("self lane ranked last: Max level save") for w in d.warnings))
        all_save = dict(codex=qv("save"), claude=qv("save"), antigravity=qv("save"))
        for urgent in (False, True):
            d = go([task()], q=quotas(max=qv("save"), **all_save), urgent=urgent)[0]
            self.assertFalse(d.lane.is_self)
        only_self = dict(codex=qv("blocked"), claude=qv("blocked"), antigravity=qv("blocked"))
        d = go([task()], q=quotas(max=qv("save"), **only_self))[0]
        self.assertTrue(d.lane.is_self)

    def test_self_restricted_when_max_unknown_or_over_70(self):
        only_self = dict(codex=qv("blocked"), claude=qv("blocked"), antigravity=qv("blocked"))
        for mq in (qv("unknown"), qv("normal", used=71.0)):
            d = go([task()], q=quotas(max=mq, **only_self))[0]
            self.assertTrue(d.lane.is_self)
            d = go([task(needs=("session_tools",))], q=quotas(max=mq, **only_self))[0]
            self.assertTrue(d.lane.is_self)
        q = quotas(max=qv("unknown"))
        d = go([task()], q=q)[0]
        self.assertFalse(d.lane.is_self)
        self.assertIn("self lane ranked last: Max level unknown; give legwork to departments or haiku/sonnet self workers, not your own model", d.warnings)
        q = {k: v for k, v in quotas().items() if k != "max"}
        self.assertFalse(go([task()], q=q)[0].lane.is_self)
        d = go([task(needs=("private_data",))], q=quotas(max=qv("normal", used=80.0), **only_self))[0]
        self.assertTrue(d.lane.is_self)
        self.assertIn("level save", d.reason)

    def test_jury_distinct_families_and_shortfall_warning(self):
        ds = go([task(jury=3)])
        self.assertEqual([d.member for d in ds], [1, 2, 3])
        self.assertEqual(len({d.lane.family for d in ds}), 3)
        ds = go([task(jury=3)], lanes("codex"), cooldowns=frozenset({"antigravity"}))
        self.assertEqual([d.member for d in ds], [1, 2, 3])
        self.assertIn("jury: member 3 is the same family as member 1", ds[2].warnings)
        self.assertTrue(ds[2].brief_note)
        only = [l for l in lanes() if l.family == "anthropic"][:1]
        ds = go([task(jury=3)], only)
        self.assertEqual(len(ds), 3)
        self.assertIn("jury: member 2 is the same family as member 1", ds[1].warnings)
        ds = go([task(jury=2)], only[:1], cooldowns=frozenset({"claude"}))
        self.assertIsNone(ds[0].lane)

    def test_jury_mixed_fill_without_shell(self):
        q = quotas(codex=qv("blocked"))
        ds = go([task(needs=("read", "shell", "tests"), jury=2)], q=q)
        self.assertEqual([d.member for d in ds], [1, 2])
        self.assertEqual(ds[0].lane.department, "claude")
        self.assertEqual(ds[1].lane.department, "antigravity")
        self.assertEqual(ds[0].brief_note, "")
        self.assertIn("jury: member 2 (antigravity) reviews without shell/tests: "
                      "no other family can run them", ds[1].warnings)
        self.assertIn("cannot run commands", ds[1].brief_note)
        ds = go([task(needs=("edit", "shell"), writes=True, jury=2)], q=q)
        self.assertEqual(len(ds), 2)
        for d in ds:
            self.assertTrue({"edit", "shell"} <= d.lane.caps)
        self.assertIn("jury: member 2 is the same family as member 1", ds[1].warnings)

    def test_jury_static_fallback_when_no_full_lane_survives(self):
        q = quotas(codex=qv("blocked"), claude=qv("blocked"), max=qv("blocked"))
        ds = go([task(needs=("read", "shell", "tests"), jury=2)], q=q)
        self.assertEqual(ds[0].lane.department, "antigravity")
        self.assertTrue(ds[0].brief_note)
        self.assertTrue(all(d.lane is not None for d in ds))

    def test_jury_fill_other_model_reestimates_cost_and_queues(self):
        only = [l for l in lanes() if l.family == "anthropic"][:1]
        seen = []

        def e(key, model, size):
            seen.append(model)
            return (0.01, 0.005) if model == only[0].models.get("M") else (0.2, 0.1)

        ds = go([task(jury=3)], only, e=e)
        base = only[0].models.get("M", "")
        for d in ds:
            self.assertEqual(d.cost_5h, 0.01 if d.model == base else 0.2)
        ds = go([task(jury=2)], only, running={only[0].department: only[0].max_parallel - 1})
        self.assertFalse(ds[0].queued)
        self.assertTrue(ds[1].queued)
        self.assertIn(f"queued: waits for a free {only[0].department} slot", ds[1].warnings)

    def test_no_candidate_decision_has_reason(self):
        d = go([task(needs=("private_data",))], q=quotas(claude=qv("blocked"), max=qv("blocked")))[0]
        self.assertIsNone(d.lane)
        self.assertTrue(d.reason)
        self.assertEqual((d.member, d.cost_5h, d.queued), (0, 0.0, False))

    def test_antigravity_done_command_warning(self):
        d = go([task(pin="antigravity", writes=True, has_done_command=True)])[0]
        self.assertIn("the bridge runs done after the worker (this lane cannot run tests)", d.warnings)
        d = go([task(pin="codex", writes=True, has_done_command=True)])[0]
        self.assertFalse([w for w in d.warnings if w.startswith("the bridge runs")])

    def test_reason_and_unverified_warning(self):
        d = go([task(pin="codex")], q=quotas(codex=qv(pace=1.0)))[0]
        self.assertIn("level normal, pace 1.00, ~5% of 5h", d.reason)
        d = go([task(needs=("read",), pin="codex")], lanes("claude-code"))[0]
        self.assertTrue(d.lane.label in d.reason)


if __name__ == "__main__":
    unittest.main()
