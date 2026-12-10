import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import plans


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.d = Path(self._t.name)
        self.addCleanup(self._t.cleanup)

    def test_plan_save_load_expire(self):
        p = plans.save_plan(self.d, {"tasks": [1]}, 1000.0)
        self.assertEqual(len(p["plan_id"]), 12)
        self.assertEqual(p["created_at"], 1000.0)
        self.assertEqual(p["expires_at"], 1000.0 + plans.PLAN_TTL_SECONDS)
        self.assertEqual(plans.PLAN_TTL_SECONDS, 3 * 3600)
        self.assertTrue((self.d / "plans" / f"{p['plan_id']}.json").exists())
        self.assertEqual(plans.load_plan(self.d, p["plan_id"], 1500.0)["tasks"], [1])
        with self.assertRaises(plans.PlanExpired):
            plans.load_plan(self.d, p["plan_id"], 1000.0 + plans.PLAN_TTL_SECONDS + 1)
        with self.assertRaises(plans.PlanNotFound):
            plans.load_plan(self.d, "nope", 1000.0)
        with self.assertRaises(plans.PlanNotFound):
            plans.load_plan(self.d, "../x", 1000.0)
        keep = plans.save_plan(self.d, {"plan_id": "fixed"}, 5.0)
        self.assertEqual(keep["plan_id"], "fixed")
        self.assertEqual([f.name for f in (self.d / "plans").iterdir()
                          if f.suffix != ".json"], [])

    def test_plan_runs_once(self):
        p = plans.save_plan(self.d, {}, 1000.0)
        got = plans.mark_started(self.d, p["plan_id"], 1100.0)
        self.assertEqual(got["started_at"], 1100.0)
        with self.assertRaises(plans.PlanAlreadyRun):
            plans.mark_started(self.d, p["plan_id"], 1200.0)
        q = plans.save_plan(self.d, {}, 1000.0)
        with self.assertRaises(plans.PlanExpired):
            plans.mark_started(self.d, q["plan_id"], 1000.0 + plans.PLAN_TTL_SECONDS + 1)

    def test_only_one_process_can_claim_plan(self):
        plan = plans.save_plan(self.d, {}, 1000.0)
        code = """
import sys, time
from pathlib import Path
import plans

root, plan_id, marker = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
write = plans._write
def slow_write(*args):
    time.sleep(0.5)
    write(*args)
plans._write = slow_write
(root / marker).touch()
deadline = time.monotonic() + 10
while len(list(root.glob('ready-*'))) < 2 and time.monotonic() < deadline:
    time.sleep(0.01)
try:
    plans.mark_started(root, plan_id, 1100.0)
except plans.PlanAlreadyRun:
    print('already run')
else:
    print('claimed')
"""
        args = [sys.executable, "-c", code, str(self.d), plan["plan_id"]]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        with subprocess.Popen([*args, "ready-first"], stdout=subprocess.PIPE, text=True, creationflags=flags) as first:
            try:
                second = subprocess.check_output([*args, "ready-second"], text=True, timeout=15, creationflags=flags)
                output, _ = first.communicate(timeout=15)
            finally:
                if first.poll() is None:
                    first.kill()
        self.assertEqual(first.returncode, 0)
        self.assertCountEqual([output.strip(), second.strip()], ["claimed", "already run"])

    def test_cleanup_plans(self):
        old = plans.save_plan(self.d, {}, 0.0)
        new = plans.save_plan(self.d, {}, 100000.0)
        (self.d / "plans" / "broken.json").write_text("{", encoding="utf-8")
        removed = plans.cleanup_plans(self.d, 100000.0 + 10)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse((self.d / "plans" / f"{old['plan_id']}.json").exists())
        self.assertTrue((self.d / "plans" / f"{new['plan_id']}.json").exists())
        self.assertEqual(plans.cleanup_plans(self.d, 100000.0 + 10), 0)


if __name__ == "__main__":
    unittest.main()
