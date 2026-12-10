from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import bridge_wait
import jobstore
import plans


class BridgeWaitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Çelikışık wait ")
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)

    def make(self, job_id, status="running", agent="codex", **extra):
        record = {"job_id": job_id, "agent": agent, "status": status,
                  "started_at": 10.0, **jobstore.owner_fields(), **extra}
        jobstore.create_job(self.data_dir, record, "brief")

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = bridge_wait.main(
                [*args, "--interval", "0.05", "--data-dir", str(self.data_dir)])
        return code, out.getvalue().splitlines()

    def finish_later(self, job_id, status="done", delay=0.2):
        def work():
            time.sleep(delay)
            jobstore.update_job(self.data_dir, job_id, {"status": status})
        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join)

    def test_all_waits_for_every_job(self):
        self.make("a1", "done")
        self.make("a2")
        self.finish_later("a2")
        start = time.monotonic()
        code, lines = self.run_main("a1", "a2", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(time.monotonic() - start, 0.15)
        self.assertEqual([l.split()[0] for l in lines], ["a1", "a2"])

    def test_any_returns_first(self):
        self.make("b1", "done")
        self.make("b2")
        code, lines = self.run_main("b1", "b2", "--any", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("b1 "))

    def test_lost_owner_exit_1(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.make("c1", server_pid=child.pid, server_started="1")
        code, lines = self.run_main("c1", "--all", "--timeout", "10")
        self.assertEqual(code, 1)
        self.assertTrue(lines[0].startswith("c1 codex lost "))

    def test_failed_and_failed_checks_exit_1(self):
        self.make("f1", "failed")
        code, _ = self.run_main("f1", "--all", "--timeout", "5")
        self.assertEqual(code, 1)
        self.make("f2", "done", checks={"passed": False})
        code, lines = self.run_main("f2", "--all", "--timeout", "5")
        self.assertEqual(code, 1)
        self.assertIn("checks=failed", lines[0])

    def test_timeout_exit_2_lists_pending(self):
        self.make("d1", "done")
        self.make("d2")
        code, lines = self.run_main("d1", "d2", "--all", "--timeout", "0.3")
        self.assertEqual(code, 2)
        self.assertTrue(lines[0].startswith("d1 "))
        self.assertEqual(lines[-1], "pending: d2")

    def test_unknown_id_exit_3(self):
        self.make("e1", "done")
        code, lines = self.run_main("e1", "nope", "--all", "--timeout", "5")
        self.assertEqual(code, 3)
        self.assertEqual(lines, ["unknown: nope"])

    def test_follows_fix_job(self):
        self.make("g1", "done", fix_job_id="g2", checks={"passed": False})
        self.make("g2")
        self.finish_later("g2", "failed")
        code, lines = self.run_main("g1", "--all", "--timeout", "10")
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 1)
        self.assertIn(" failed ", lines[0])
        self.assertTrue(lines[0].endswith(" fix=g2"))

    def make_jury(self, summaries=None, member_status=("done", "running"), **extra):
        members = []
        for n, status in enumerate(member_status):
            job_id = f"j{n}"
            self.make(job_id, status, plan_id="plan1", task_id="t", member=n, **extra)
            members.append({"member": n, "job_id": job_id, "department": "codex"})
        plan = {"plan_id": "plan1", "expires_at": 1e12,
                "jury_groups": {"t": {"group_id": "plan1-t-jury", "members": members}}}
        if summaries is not None:
            plan["jury_summaries"] = {"t": summaries}
        plans.save_plan(self.data_dir, plan, 1.0)

    def settle_later(self, delay=0.2):
        def work():
            time.sleep(delay)
            plan = plans._read(self.data_dir, "plan1")
            plan["jury_summaries"] = {"t": {"jury_summary_job_id": "sum1"}}
            plans._write(plans._path(self.data_dir, "plan1"), plan)
            jobstore.update_job(self.data_dir, "j1", {"status": "done"})
        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join)

    def test_juror_wait_covers_summary_job(self):
        self.make_jury({"jury_summary_job_id": "sum1"}, ("done", "done"))
        self.make("sum1", agent="claude", jury_summary_for="plan1-t-jury")
        self.finish_later("sum1")
        code, lines = self.run_main("j0", "j1", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertEqual(lines.count("jury summary: read sum1"), 1)
        self.assertTrue(lines[-1].startswith("sum1 claude done "))

    def test_juror_wait_waits_for_summary_decided_by_last_juror(self):
        self.make_jury()
        self.make("sum1", agent="claude", jury_summary_for="plan1-t-jury")
        self.finish_later("sum1", delay=0.5)
        self.settle_later()
        code, lines = self.run_main("j0", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertTrue(lines[-1].startswith("sum1 claude done "))

    def test_juror_wait_summary_failure_exit_1(self):
        self.make_jury({"jury_summary_job_id": "sum1"}, ("done", "done"))
        self.make("sum1", "failed", agent="claude")
        code, lines = self.run_main("j0", "--all", "--timeout", "10")
        self.assertEqual(code, 1)

    def test_juror_wait_ends_when_no_summary_comes(self):
        for fields in ({"jury_summary": "orchestrator"},
                       {"jury_summary": "failed", "jury_summary_error": "x"}):
            with self.subTest(fields=fields):
                self.make_jury(fields, ("done", "done"))
                code, lines = self.run_main("j0", "j1", "--all", "--timeout", "10")
                self.assertEqual(code, 0)
                first = ["j0", "j1"] + (["jury"] if fields["jury_summary"] == "orchestrator" else [])
                self.assertEqual([l.split()[0] for l in lines], first)

    def test_juror_wait_says_summary_left_to_orchestrator_once(self):
        self.make_jury({"jury_summary": "orchestrator"}, ("done", "done"),
                       jury_summary="orchestrator")
        code, lines = self.run_main("j0", "j1", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertEqual(lines.count("jury summary: none for t (short outputs); "
                                     "read the members yourself"), 1)
        self.assertEqual(len(lines), 3)

    def test_playbook_documents_missing_self_report_fallback(self):
        playbook = Path(bridge_wait.__file__).with_name("playbook.md").read_text(encoding="utf-8")
        lines = playbook.splitlines()
        report_line = next(i for i, line in enumerate(lines) if "report_path" in line)
        self.assertEqual(lines[report_line + 1],
                         "- If the bridge jurors finish first, no summary job starts; read the members yourself.")

    def test_playbook_documents_jury_repair_and_research_checks(self):
        playbook = Path(bridge_wait.__file__).with_name("playbook.md").read_text(encoding="utf-8")
        self.assertTrue(playbook.startswith("Playbook version 2026-12-09.3\n"))
        own_turns = playbook.split("## Your own turns", 1)[1].split("## 1.", 1)[0]
        self.assertIn("Research whose numbers decide the answer gets `jury` 2", own_turns)
        self.assertIn("Do not search or open pages yourself to spot-check them.", own_turns)
        section6 = playbook.split("## 6. When a job ends", 1)[1].split("## 7.", 1)[0]
        self.assertIn("is replaced once by the bridge", section6)
        self.assertIn("`JURY_DEGRADED`", section6)
        self.assertIn("plan a new read task", section6)

    def test_juror_wait_explains_missing_self_report(self):
        fields = {"jury_summary": "orchestrator", "jury_summary_reason": "self report missing"}
        for published in (False, True):
            with self.subTest(published=published):
                self.make_jury(fields, ("done", "done"), **(fields if published else {}))
                code, lines = self.run_main("j0", "j1", "--all", "--timeout", "10")
                self.assertEqual(code, 0)
                self.assertEqual(lines[-1], "jury summary: none for t (self report missing when the "
                                 "bridge jurors finished); read the members yourself")
                self.assertEqual(len(lines), 3)

    def test_juror_wait_ends_when_groups_not_saved_or_jurors_all_done(self):
        self.make("k1", "done", plan_id="missing", task_id="t", member=0)
        code, lines = self.run_main("k1", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 1)
        self.make_jury(None, ("done", "done"))
        code, lines = self.run_main("j0", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 1)

    def test_juror_wait_reports_degraded_jury(self):
        error = "JURY_DEGRADED: 1 usable report(s), no summary; failed members: j0 (WORKER_ERROR); read C:/r/2-codex.md"
        self.make_jury({"jury_summary": "degraded", "jury_summary_error": error}, ("failed", "done"))
        code, lines = self.run_main("j0", "j1", "--all", "--timeout", "10")
        self.assertEqual(code, 1)
        self.assertEqual(lines.count(f"jury summary: none for t ({error})"), 1)
        self.assertEqual(len(lines), 3)

    def test_juror_wait_prefers_the_plans_newest_summary(self):
        self.make_jury({"jury_summary_job_id": "sum2"}, ("done", "done"), jury_summary_job_id="sum1")
        self.make("sum1", "done", agent="claude", jury_summary_for="plan1-t-jury")
        self.make("sum2", "done", agent="claude", jury_summary_for="plan1-t-jury")
        code, lines = self.run_main("j1", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertIn("jury summary: read sum2", lines)
        self.assertNotIn("jury summary: read sum1", lines)

    def test_juror_wait_follows_a_replaced_member(self):
        self.make_jury({"jury_summary_job_id": "sum1"}, ("failed", "done"))
        jobstore.update_job(self.data_dir, "j0", {"jury_replaced_by": "r1"})
        self.make("r1", plan_id="plan1", task_id="t", member=0, jury_replacement_for="j0")
        self.make("sum1", "done", agent="claude", jury_summary_for="plan1-t-jury")
        self.finish_later("r1")
        code, lines = self.run_main("j0", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertIn("jury member replaced: j0 -> r1", lines)
        self.assertTrue(any(line.startswith("r1 codex done ") for line in lines))
        self.assertTrue(any(line.startswith("sum1 claude done ") for line in lines))
        self.assertEqual(lines[0].split()[:3], ["j0", "codex", "failed"])

    def test_juror_wait_with_unreadable_replacement_fails(self):
        self.make_jury({"jury_summary": "degraded", "jury_summary_error": "JURY_DEGRADED: x"}, ("failed", "done"))
        jobstore.update_job(self.data_dir, "j0", {"jury_replaced_by": "zz9"})
        code, lines = self.run_main("j0", "--all", "--timeout", "10")
        self.assertEqual(code, 1)
        self.assertFalse(any(line.startswith("jury member replaced") for line in lines))

    def test_replaced_juror_does_not_announce_a_stale_summary(self):
        self.make_jury({"jury_summary_job_id": "sum0"}, ("failed", "done"))
        jobstore.update_job(self.data_dir, "j0", {"jury_replaced_by": "r1"})
        self.make("r1", plan_id="plan1", task_id="t", member=0, jury_replacement_for="j0")
        self.make("sum0", "done", agent="claude", jury_summary_for="plan1-t-jury")
        self.make("sum1", "done", agent="claude", jury_summary_for="plan1-t-jury")

        def work():
            time.sleep(0.3)
            plan = plans._read(self.data_dir, "plan1")
            plan["jury_groups"]["t"]["members"][0]["job_id"] = "r1"
            plan["jury_summaries"] = {"t": {"jury_summary_job_id": "sum1"}}
            plans._write(plans._path(self.data_dir, "plan1"), plan)
            jobstore.update_job(self.data_dir, "r1", {"status": "done"})
        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join)
        code, lines = self.run_main("j0", "--all", "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertIn("jury summary: read sum1", lines)
        self.assertNotIn("jury summary: read sum0", lines)

    def test_juror_wait_times_out_on_running_summary(self):
        self.make_jury({"jury_summary_job_id": "sum1"}, ("done", "done"))
        self.make("sum1", agent="claude")
        code, lines = self.run_main("j0", "--all", "--timeout", "0.3")
        self.assertEqual(code, 2)
        self.assertEqual(lines[-1], "pending: sum1")

    def test_next_line_for_finished_writer_job_only(self):
        self.make("n1", "done", plan_id="p", task_id="T", branch="task/p-t", base="abc1234",
                  checks={"passed": True})
        self.make("n2", "done")
        self.make("n3", "failed", plan_id="p", task_id="T", branch="task/p-t")
        code, lines = self.run_main("n1", "n2", "n3", "--all", "--timeout", "10")
        self.assertEqual(code, 1)
        self.assertEqual([l.split()[0] for l in lines], ["n1", "n2", "n3", "next"])
        self.assertEqual(lines[-1], "next n1: " + jobstore.next_step(jobstore.read_job(self.data_dir, "n1")))
        self.assertIn('"git diff abc1234 task/p-t"', lines[-1])
        code, lines = self.run_main("n2", "--timeout", "10")
        self.assertEqual((code, len(lines)), (0, 1))

    def test_line_format(self):
        record = {"job_id": "h1", "agent": "claude", "status": "done",
                  "branch": "task/p-t1", "checks": {"passed": True}}
        result = {"ok": True, "error": None, "output_chars": 120,
                  "files_changed": 3}
        self.assertEqual(
            bridge_wait.job_line(record, result),
            "h1 claude done error=- files=3 output=120 checks=passed "
            "branch=task/p-t1")
        record["fix_job_id"] = "h2"
        record["status"] = "failed"
        self.assertEqual(
            bridge_wait.job_line(record, {"error": "TIMEOUT"}),
            "h1 claude failed error=TIMEOUT files=- output=- checks=passed "
            "branch=task/p-t1 fix=h2")
        self.assertEqual(
            bridge_wait.job_line({"job_id": "h3", "agent": "codex",
                                  "status": "running",
                                  **jobstore.owner_fields()}, None),
            "h3 codex running error=- files=- output=- checks=- branch=-")


if __name__ == "__main__":
    unittest.main()
