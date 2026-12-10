import tempfile
import unittest
from pathlib import Path

import briefs
import jobstore
import jury


def _group(n=2, cwd="C:/w"):
    return {"group_id": jury.group_id("p1", "T1"), "plan_id": "p1", "task_id": "T1",
            "goal": "review", "cwd": cwd,
            "members": [{"member": i, "job_id": f"j{i}", "department": f"dep{i}"} for i in range(1, n + 1)]}


class JuryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name)

    def _job(self, job_id, status, output="", error="", code=""):
        jobstore.create_job(self.data, {"job_id": job_id, "status": status}, "brief")
        if status != "running":
            jobstore.write_result(self.data, job_id, {"ok": status == "done", "output": output,
                                                      "error": error, "error_code": code})

    def test_group_id_valid(self):
        gid = jury.group_id("p1", "T1")
        self.assertEqual(gid, "p1-T1-jury")
        jobstore.job_dir(self.data, gid)

    def test_collect_waits_for_all_members(self):
        self._job("j1", "done", "hello")
        self._job("j2", "running")
        # running record without live owner would be "lost"; make owner this process
        jobstore.update_job(self.data, "j2", jobstore.owner_fields())
        g = _group()
        out = jury.collect(self.data, g)
        self.assertFalse(out["done"])
        self.assertFalse((self.data / "jobs" / g["group_id"] / "inputs").exists())

    def test_collect_writes_inputs(self):
        self._job("j1", "done", "hello")
        self._job("j2", "failed", error="boom", code="WORKER_ERROR")
        g = _group()
        out = jury.collect(self.data, g)
        self.assertTrue(out["done"])
        self.assertEqual([m["member"] for m in out["members"]], [1, 2])
        m1, m2 = out["members"]
        self.assertEqual(Path(m1["path"]).name, "1-dep1.md")
        self.assertEqual(Path(m1["path"]).read_text(encoding="utf-8"), "hello")
        self.assertEqual(m1["chars"], 5)
        self.assertEqual(m2["status"], "failed")
        self.assertIn("boom", Path(m2["path"]).read_text(encoding="utf-8"))
        self.assertEqual(out["total_chars"], m1["chars"] + m2["chars"])

    def test_collect_mixed_group_preserves_self_report(self):
        self._job("j1", "done", "bridge report")
        group = _group()
        group["members"][1].update(job_id="", department="self")
        report = jury.self_report_path(self.data, group["group_id"], 2)
        report.parent.mkdir(parents=True)
        report.write_text("self report", encoding="utf-8")
        out = jury.collect(self.data, group)
        self.assertTrue(out["done"])
        self.assertEqual([m["member"] for m in out["members"]], [1])
        self.assertEqual(out["total_chars"], len("bridge report"))
        self.assertEqual((report.parent / "1-dep1.md").read_text(encoding="utf-8"), "bridge report")
        self.assertEqual(report.read_text(encoding="utf-8"), "self report")

    def test_collect_marks_usable_reports_and_clears_stale_slot_files(self):
        self._job("j1", "done", "  ")
        self._job("j2", "failed", error="WORKER_ERROR", code="WORKER_ERROR")
        jobstore.update_job(self.data, "j2", {"agent": "codex"})
        group = _group()
        inputs = self.data / "jobs" / group["group_id"] / "inputs"
        inputs.mkdir(parents=True)
        (inputs / "2-antigravity.md").write_text("Member failed: WORKER_ERROR", encoding="utf-8")
        (inputs / "2-self.md").write_text("", encoding="utf-8")
        out = jury.collect(self.data, group)
        m1, m2 = out["members"]
        self.assertEqual((m1["usable"], m1["job_id"]), (False, "j1"))
        self.assertTrue(m1["error"].startswith("EMPTY_OUTPUT"))
        self.assertEqual((m2["usable"], m2["error"], m2["department"]), (False, "WORKER_ERROR", "codex"))
        self.assertEqual(sorted(p.name for p in inputs.glob("*.md")), ["1-dep1.md", "2-codex.md", "2-self.md"])
        self.assertTrue(jury.usable_result({"ok": True, "output": "x"}))
        self.assertFalse(jury.usable_result({"ok": True, "output": " "}))
        self.assertFalse(jury.usable_result({"ok": False, "output": "x"}))

    def test_short_outputs_left_to_orchestrator(self):
        self._job("j1", "done", "a")
        self._job("j2", "done", "b")
        out = jury.collect(self.data, _group())
        self.assertLessEqual(out["total_chars"], jury.SUMMARY_THRESHOLD_CHARS)

    def test_summary_task_shape(self):
        self._job("j1", "done", "x" * 100)
        self._job("j2", "done", "y" * 100)
        g = _group()
        out = jury.collect(self.data, g)
        task = jury.summary_task(g, self.data / "jobs" / g["group_id"] / "inputs")
        brief, problems, _ = briefs.parse_task(task)
        self.assertEqual(problems, [])
        self.assertEqual(task["id"], "T1-summary")
        self.assertEqual(task["needs"], ["read"])
        self.assertEqual(task["size"], "S")
        self.assertEqual(task["output"], jury.SUMMARY_OUTPUT)
        self.assertEqual(task["done"], "every section present")
        self.assertEqual(task["cwd"], "C:/w")
        self.assertEqual(sorted(task["inputs"]), sorted(m["path"] for m in out["members"]))

    def test_summary_task_size_and_id_cut(self):
        g = _group()
        g["task_id"] = "t" * 60
        d = self.data / "inp"
        d.mkdir()
        (d / "1-dep1.md").write_text("x" * 20000, encoding="utf-8")
        (d / "2-dep2.md").write_text("y" * 20000, encoding="utf-8")
        task = jury.summary_task(g, d)
        self.assertEqual(task["size"], "M")
        self.assertEqual(len(task["id"]), 40)
        self.assertEqual(briefs.parse_task(task)[1], [])


if __name__ == "__main__":
    unittest.main()
