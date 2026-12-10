import asyncio
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime
from hashlib import sha1
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import budget
import dispatch
import jobstore
import jury
import plans
import worktrees
from checks import CheckResult
from routing import QuotaView


MANIFEST = json.loads((Path(__file__).resolve().parents[1] / "departments.json").read_text(
    encoding="utf-8"))


def task(task_id="read", **fields):
    return {"id": task_id, "goal": "Review the implementation.", "inputs": ["design-notes.md"],
            "needs": ["read"], "size": "S", "output": "Three bullets.",
            "done": "Report the findings.", **fields}


def writer(cwd, task_id="write", **fields):
    return task(task_id, **{"goal": "Implement the change.\nKeep callers working.",
                           "needs": ["read", "edit"], "done": "run tests",
                           "cwd": str(cwd), "owned_paths": ["./owned.txt"],
                           "pin": "codex", **fields})


def department(level="normal", left=0.8, pace=1.0):
    return {"level": level, "buckets": [
        {"window_minutes": 300, "left": left},
        {"window_minutes": 10080, "left": 0.6, "pace": pace},
    ]}


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(self._clear_temp)
        self.temp = None
        self.data = Path("test-dispatch-data")
        self.now = 1800000000.0
        self.plans = {}
        self.report = {"departments": {
            "codex": department(pace=1.3),
            "claude": department(),
            "antigravity": department(),
        }}
        self.costs = Mock()
        self.costs.estimate.return_value = (0.0126, 0.0026)
        self.start = AsyncMock(side_effect=lambda spec: f"job-{self.start.await_count}")
        self.deps = dispatch.Deps(
            data_dir=self.data, manifest=deepcopy(MANIFEST), verified={}, costs=self.costs,
            budget_report=Mock(side_effect=self.budget_report),
            own_usage=Mock(side_effect=lambda raw: budget.parse_own_usage(raw) or None),
            running=Mock(return_value={}), cooldowns=Mock(return_value=frozenset()),
            start_job=self.start, refresh_quota=AsyncMock(return_value=None),
            fix_round=AsyncMock(return_value="fix-id"), now=lambda: self.now,
            save_plan=Mock(side_effect=self.save_plan), load_plan=Mock(side_effect=self.load_plan),
            mark_started=Mock(side_effect=self.mark_started),
            writer_path=lambda path: path.absolute(), repo_root=Mock(return_value=None),
            repo_dirty=Mock(return_value=False),
            ensure_repo=Mock(), base_for_worktrees=Mock(), add_worktree=Mock(),
            mkdir=Mock(), commit_all=Mock(), changed_files=Mock(return_value=[]),
            diff_stat=Mock(return_value=""), run_done=Mock(return_value=CheckResult(
                True, 0, False, 0.1, "OK")),
            list_jobs=Mock(return_value=[]),
            effective_status=Mock(side_effect=lambda job: job.get("status", "")),
            sleep=AsyncMock(), monotonic=lambda: self.now,
        )

    def _clear_temp(self):
        if self.temp is not None:
            self.temp.cleanup()

    def use_git(self):
        self.temp = tempfile.TemporaryDirectory(prefix="Dispatch Çelikışık ")
        folder = Path(self.temp.name).resolve()
        self.deps.data_dir = folder / "Bridge Data"
        for name in ("repo_root", "ensure_repo", "base_for_worktrees", "add_worktree",
                     "commit_all", "changed_files", "diff_stat"):
            setattr(self.deps, name, getattr(worktrees, name))
        self.deps.writer_path = dispatch._writer_path
        self.deps.repo_dirty = dispatch._repo_dirty
        self.deps.mkdir = dispatch._mkdir
        root = folder / "Working Repo"
        root.mkdir()
        return root

    def use_job_store(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.deps.data_dir = Path(temp.name)
        self.deps.save_plan = plans.save_plan
        self.deps.load_plan = plans.load_plan
        self.deps.mark_started = plans.mark_started
        self.deps.list_jobs = jobstore.list_jobs
        self.deps.effective_status = jobstore.effective_status

        def start(spec):
            job_id = f"job-{self.start.await_count}"
            jobstore.create_job(self.deps.data_dir, {**spec, "job_id": job_id,
                                "status": "running", "started_at": self.now}, spec["prompt"])
            return job_id

        self.start.side_effect = start

    async def finish_member(self, job_id, output):
        data = self.deps.data_dir
        record = jobstore.read_job(data, job_id)
        result = {"ok": True, "output": output}
        fields = await dispatch.after_job({**record, "result": result}, self.deps)
        jobstore.write_result(data, job_id, result)
        jobstore.update_job(data, job_id, {**fields, "status": "done"})

    def budget_report(self, own):
        report = deepcopy(self.report)
        if own:
            report["departments"]["max"] = budget.build_report({}, own, self.now, {})[
                "departments"]["max"]
        return report

    def save_plan(self, _, document, now):
        plan_id = f"plan-{len(self.plans) + 1}"
        plan = dict(document, plan_id=plan_id, created_at=now,
                    expires_at=now + plans.PLAN_TTL_SECONDS)
        self.plans[plan_id] = deepcopy(plan)
        json.dumps(plan)
        return plan

    def load_plan(self, _, plan_id, now):
        if plan_id not in self.plans:
            raise plans.PlanNotFound(plan_id)
        plan = self.plans[plan_id]
        if now > plan["expires_at"]:
            raise plans.PlanExpired(plan_id)
        return deepcopy(plan)

    def mark_started(self, data, plan_id, now):
        plan = self.load_plan(data, plan_id, now)
        if "started_at" in plan:
            raise plans.PlanAlreadyRun(plan_id)
        plan["started_at"] = now
        self.plans[plan_id] = deepcopy(plan)
        return plan

    async def plan(self, *tasks):
        return await dispatch.plan_dispatch(list(tasks), self.deps)

    async def run_plan(self, *tasks, **options):
        plan = await self.plan(*tasks)
        self.assertTrue(plan["ok"], plan)
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps, **options)
        self.assertTrue(result["ok"], result)
        return result

    async def run_mixed_jury(self, *other_tasks):
        self.use_job_store()
        self.deps.mkdir.side_effect = dispatch._mkdir
        self.report["departments"]["claude"] = department("blocked")
        return await self.run_plan(task(jury=3), *other_tasks)

    def review_fixture(self, output="Shared findings: X"):
        self.use_job_store()
        data = self.deps.data_dir
        inputs = jobstore.job_dir(data, "p1-T1-jury") / "inputs"
        inputs.mkdir(parents=True)
        (inputs / "1-codex.md").write_text("report one", encoding="utf-8")
        (inputs / "2-claude.md").write_text("report two", encoding="utf-8")
        jobstore.create_job(data, {"job_id": "sum1", "status": "done",
                                   "jury_summary_for": "p1-T1-jury"}, "brief")
        jobstore.write_result(data, "sum1", {"ok": True, "output": output})
        return data

    async def test_from_review_adds_summary_and_reports_to_inputs_and_brief(self):
        data = self.review_fixture()
        await self.run_plan(task(from_review="sum1"))
        prompt = self.start.await_args.args[0]["prompt"]
        summary = data / "jobs" / "sum1" / "summary.md"
        self.assertEqual(summary.read_text(encoding="utf-8"), "Shared findings: X")
        inputs = jobstore.job_dir(data, "p1-T1-jury") / "inputs"
        self.assertEqual(sorted(p.name for p in inputs.glob("*.md")), ["1-codex.md", "2-claude.md"])
        listed = [str(summary.resolve()), str((inputs / "1-codex.md").resolve()),
                  str((inputs / "2-claude.md").resolve())]
        self.assertIn("## Inputs\n- design-notes.md\n" + "".join(f"- {p}\n" for p in listed)
                      + "\n## Review findings\n", prompt)

    async def test_late_self_report_reaches_continuation_without_starting_summary(self):
        import server

        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        launched = await self.run_mixed_jury(writer(Path.cwd()))
        [self_row] = launched["self"]
        report = Path(self_row["report_path"])
        judges = [row for row in launched["jobs"] if row["task_id"] == "read"]
        [writer_row] = [row for row in launched["jobs"] if row["task_id"] == "write"]
        for judge in judges:
            await self.finish_member(judge["job_id"], "x" * jury.SUMMARY_THRESHOLD_CHARS)
        self.assertEqual(self.start.await_count, 3)
        review = judges[0]["job_id"]
        record = jobstore.read_job(self.deps.data_dir, review)
        self.assertEqual(record["jury_summary_reason"], "self report missing")
        report.write_text("Self report.", encoding="utf-8")
        fields = await dispatch._finish_jury(launched["plan_id"], "read", self.deps)
        self.assertEqual(fields, {"jury_summary": "orchestrator",
                                  "jury_summary_reason": "self report missing"})
        self.assertEqual(self.start.await_count, 3)
        with patch.object(server, "_data_dir", return_value=self.deps.data_dir):
            checked = json.loads(await server.check_agent_job(review))
        self.assertIn(str(report), checked["jury_member_outputs"])
        await self.finish_member(writer_row["job_id"], "Ready for review.")

        result = await dispatch.continue_job(writer_row["job_id"], self.deps,
                                             from_review=review)
        self.assertTrue(result["ok"], result)
        self.assertNotIn("warnings", result)
        prompt = self.start.await_args.args[0]["prompt"]
        for path in report.parent.glob("*.md"):
            self.assertIn(f"- {path}", prompt)
        self.assertIn(f"- {report}", prompt)

    async def test_continue_from_review_warns_about_missing_self_report(self):
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        launched = await self.run_mixed_jury(writer(Path.cwd()))
        [self_row] = launched["self"]
        judges = [row for row in launched["jobs"] if row["task_id"] == "read"]
        [writer_row] = [row for row in launched["jobs"] if row["task_id"] == "write"]
        for judge in judges:
            await self.finish_member(judge["job_id"], "Bridge report.")
        await self.finish_member(writer_row["job_id"], "Ready for review.")

        result = await dispatch.continue_job(writer_row["job_id"], self.deps,
                                             from_review=judges[0]["job_id"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["warnings"], [
            f"REVIEW_SELF_MISSING: member {self_row['member']} (self) wrote no report "
            f"at {self_row['report_path']}; put what you accept from it in note"])

    async def test_empty_self_report_is_missing(self):
        import server

        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        for content in ("", " \t\n"):
            with self.subTest(content=content):
                self.start.reset_mock()
                launched = await self.run_mixed_jury(writer(Path.cwd()))
                [row] = launched["self"]
                report = Path(row["report_path"])
                report.write_text(content, encoding="utf-8")
                judges = [job for job in launched["jobs"] if job["task_id"] == "read"]
                [writer_row] = [job for job in launched["jobs"] if job["task_id"] == "write"]
                for judge in judges:
                    await self.finish_member(judge["job_id"], "x" * jury.SUMMARY_THRESHOLD_CHARS)
                await self.finish_member(writer_row["job_id"], "Ready for review.")
                review = judges[0]["job_id"]
                with self.subTest(check="summary"):
                    self.assertEqual(self.start.await_count, 3)
                with self.subTest(check="job output paths"):
                    with patch.object(server, "_data_dir", return_value=self.deps.data_dir):
                        checked = json.loads(await server.check_agent_job(review))
                    self.assertEqual(checked["jury_member_outputs"],
                                     sorted(str(p) for p in report.parent.glob("*.md") if p != report))

                result = await dispatch.continue_job(writer_row["job_id"], self.deps, from_review=review)
                self.assertTrue(result["ok"], result)
                with self.subTest(check="warning"):
                    self.assertTrue(any(w.startswith("REVIEW_SELF_MISSING:") for w in result.get("warnings", [])))
                with self.subTest(check="continuation prompt"):
                    self.assertNotIn(str(report), self.start.await_args.args[0]["prompt"])

    async def test_from_review_rejects_juror_while_group_is_running(self):
        launched = await self.run_mixed_jury()
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "Bridge report.")
        report = Path(launched["self"][0]["report_path"])
        report.write_text("Self report.", encoding="utf-8")

        paths, issue = dispatch._review_inputs(first, self.deps)
        self.assertEqual(paths, [])
        self.assertIn("jury collection is unfinished", issue)
        self.assertIn(last, issue)
        jobstore.update_job(self.deps.data_dir, last, {"status": "done"})
        self.assertIn("jury collection is unfinished", dispatch._review_inputs(first, self.deps)[1])

    async def test_from_review_rejects_empty_inputs_folder(self):
        data = self.review_fixture()
        jobstore.update_job(data, "sum1", {"jury_summary_for": "other-group"})
        jobstore.create_job(data, {"job_id": "jur1", "status": "done", "plan_id": "p1",
                                   "task_id": "T1"}, "brief")
        inputs = jobstore.job_dir(data, "p1-T1-jury") / "inputs"
        for path in inputs.glob("*.md"):
            path.unlink()
        self.assertIn("no member reports or summary", dispatch._review_inputs("jur1", self.deps)[1])

    async def test_from_review_rejects_unknown_non_summary_and_unfinished_jobs(self):
        self.review_fixture()
        data = self.deps.data_dir
        jobstore.create_job(data, {"job_id": "plain", "status": "done"}, "brief")
        jobstore.create_job(data, {"job_id": "run1", "status": "running",
                                   "jury_summary_for": "g"}, "brief")
        self.deps.effective_status = lambda job: job.get("status", "")
        for job_id, text in (("nope", "unknown job id"), ("plain", "not a jury summary"),
                             ("run1", "is running, not done"), ("../x", "unknown job id")):
            with self.subTest(job_id):
                result = await self.plan(task(from_review=job_id))
                self.assertEqual(result["error"], "BRIEF_INCOMPLETE")
                self.assertIn(text, result["problems"]["read"][0])

    async def test_from_review_accepts_a_juror_with_the_summary_when_one_exists(self):
        data = self.review_fixture()
        jobstore.create_job(data, {"job_id": "jur1", "status": "done", "plan_id": "p1",
                                   "task_id": "T1"}, "brief")
        paths, issue = dispatch._review_inputs("jur1", self.deps)
        self.assertEqual(issue, "")
        inputs = jobstore.job_dir(data, "p1-T1-jury") / "inputs"
        self.assertEqual(paths, [str((data / "jobs" / "sum1" / "summary.md").resolve()),
                                 str((inputs / "1-codex.md").resolve()),
                                 str((inputs / "2-claude.md").resolve())])

    async def test_from_review_juror_without_summary_gets_only_member_reports(self):
        data = self.review_fixture()
        jobstore.update_job(data, "sum1", {"jury_summary_for": "other-group"})
        jobstore.create_job(data, {"job_id": "jur1", "status": "done", "plan_id": "p1",
                                   "task_id": "T1", "jury_summary": "orchestrator"}, "brief")
        paths, issue = dispatch._review_inputs("jur1", self.deps)
        self.assertEqual(issue, "")
        self.assertEqual([Path(p).name for p in paths], ["1-codex.md", "2-claude.md"])

    async def test_from_review_rejects_unfinished_juror_and_unrelated_job(self):
        data = self.review_fixture()
        jobstore.create_job(data, {"job_id": "jur2", "status": "running", "plan_id": "p1",
                                   "task_id": "T1"}, "brief")
        jobstore.create_job(data, {"job_id": "solo", "status": "done", "plan_id": "p1",
                                   "task_id": "W"}, "brief")
        self.deps.effective_status = lambda job: job.get("status", "")
        self.assertIn("is running, not done", dispatch._review_inputs("jur2", self.deps)[1])
        self.assertIn("is not a jury summary job",
                      dispatch._review_inputs("solo", self.deps)[1])


    def test_quota_views_uses_lowest_bucket_per_window(self):
        report = {"departments": {
            "codex": {"level": "save", "buckets": [
                {"window_minutes": 300, "left": 0.6},
                {"window_minutes": 300, "left": 0.25},
                {"window_minutes": 10080, "left": 0.6, "pace": 0.7},
                {"window_minutes": 10080, "left": 0.4, "pace": 1.2},
                {"window_minutes": 60, "left": 0.0, "pace": 0.0},
            ]},
            "antigravity": {"level": "unknown", "buckets": []},
        }}
        self.assertEqual(dispatch.quota_views(report), {
            "codex": QuotaView("save", 0.25, 0.4, 1.2, 75.0),
            "antigravity": QuotaView("unknown", None, None, None),
        })

    async def test_plan_brief_incomplete_lists_problems(self):
        result = await self.plan({"id": "bad", "needs": ["edit"]}, task("other", size="XL"))
        self.assertEqual(result["error"], "BRIEF_INCOMPLETE")
        self.assertEqual(set(result["problems"]), {"bad", "other"})
        self.assertIn("goal: missing", result["problems"]["bad"])
        self.assertIn("cwd: required for a task that edits", result["problems"]["bad"])
        self.deps.save_plan.assert_not_called()
        self.deps.budget_report.assert_not_called()

    async def test_plan_rejects_duplicate_ids(self):
        self.assertEqual((await self.plan(task(), task()))["error"], "DUPLICATE_TASK_ID")
        self.deps.save_plan.assert_not_called()

    async def test_plan_no_lane_error(self):
        result = await self.plan(task(needs=["session_tools"], pin="codex"))
        self.assertEqual(result["error"], "NO_LANE")
        self.assertIn("session_tools", result["tasks"]["read"])
        self.deps.save_plan.assert_not_called()

    async def test_plan_shape_and_totals(self):
        result = await self.plan(task("a", pin="codex"), task("b", pin="codex"))
        self.assertEqual(set(result), {"ok", "plan_id", "expires_at", "orchestrator",
                                       "urgent", "tasks", "totals", "warnings"})
        self.assertEqual(datetime.fromisoformat(result["expires_at"]).timestamp(),
                         self.now + 3 * 3600)
        row = result["tasks"][0]
        self.assertEqual(set(row), {"task_id", "member", "lane", "model", "effort", "reason",
                                    "cost_5h", "cost_week", "queued", "writes", "git", "warnings"})
        self.assertEqual(row["lane"], "codex/read-only")
        self.assertEqual(row["cost_5h"], 0.013)
        self.assertEqual(result["totals"], {"codex": {"cost_5h": 0.025, "cost_week": 0.005}})
        self.start.assert_not_awaited()

    async def test_plan_reports_git_facts_without_side_effects(self):
        root = self.use_git()
        (root / "owned.txt").write_text("initial")
        planned = await self.plan(writer(root))
        self.assertEqual(planned["tasks"][0]["git"], {"repo": None, "init": True, "dirty": False})
        self.assertFalse((root / ".git").exists())
        self.assertFalse((root / ".gitignore").exists())
        worktrees.ensure_repo(root)
        (root / "owned.txt").write_text("dirty")
        before_index = (root / ".git" / "index").read_bytes()
        before_head = worktrees.git(["rev-parse", "HEAD"], root)
        planned = await self.plan(writer(root))
        self.assertEqual(planned["tasks"][0]["git"],
                         {"repo": str(root), "init": False, "dirty": True})
        self.assertEqual((root / ".git" / "index").read_bytes(), before_index)
        self.assertEqual(worktrees.git(["rev-parse", "HEAD"], root), before_head)
        self.assertFalse((self.deps.data_dir / "worktrees").exists())

    async def test_run_starts_bridge_jobs_and_returns_self_briefs(self):
        result = await self.run_plan(task(cwd="reader cwd"), task(
            "session", needs=["session_tools"], cwd="session cwd"))
        [job] = result["jobs"]
        [self_job] = result["self"]
        [call] = self.start.await_args_list
        spec = call.args[0]
        self.assertEqual(set(spec), {"agent", "mode", "model", "effort", "team", "cwd",
                                     "prompt", "timeout_seconds", "plan_id", "task_id", "member",
                                     "branch", "worktree", "base", "dirty", "done",
                                     "owned_paths", "quota_before", "needs", "size",
                                     "orchestrator", "urgent"})
        self.assertEqual(spec["needs"], ["read"])
        self.assertEqual(spec["timeout_seconds"], {"S": 600, "M": 1800, "L": 3600}[spec["size"]])
        self.assertEqual(spec["cwd"], "reader cwd")
        self.assertEqual(spec["done"], "")
        self.assertIn("Acceptance: Report the findings.", spec["prompt"])
        self.assertEqual(spec["quota_before"], {"left_5h": 0.8, "left_week": 0.6})
        self.assertEqual(job["worktree"], "")
        self.assertEqual(self_job["cwd"], "session cwd")
        self.assertEqual(self_job["model"], "haiku")
        self.assertEqual(self_job["worktree"], "")
        self.assertNotIn("report_path", self_job)
        self.assertEqual(result["wait_command"],
                         f'"{sys.executable}" "{Path(dispatch.__file__).with_name("bridge_wait.py")}" '
                         f'{job["job_id"]} --all --data-dir "{self.data}"')
        self.deps.ensure_repo.assert_not_called()

    async def test_run_creates_jury_inputs_through_deps_after_persisting(self):
        self.use_job_store()
        self.report["departments"]["claude"] = department("blocked")
        events = Mock()
        events.persist.side_effect = self.deps.persist_plan
        events.mkdir.side_effect = dispatch._mkdir
        self.deps.persist_plan = events.persist
        self.deps.mkdir = events.mkdir
        launched = await self.run_plan(task(jury=3))
        [row] = launched["self"]
        self.assertEqual([call[0] for call in events.mock_calls], ["persist", "mkdir"])
        events.mkdir.assert_called_once_with(Path(row["report_path"]).parent)

    async def test_run_leaves_no_jury_inputs_when_persist_fails(self):
        self.deps.persist_plan = Mock(side_effect=OSError("cannot save"))
        launched = await self.run_mixed_jury()
        self.assertTrue(any(w.startswith("JURY_GROUPS_NOT_SAVED:") for w in launched["warnings"]))
        group = jury.group_id(launched["plan_id"], "read")
        self.assertFalse((jobstore.job_dir(self.deps.data_dir, group) / "inputs").exists())
        self.deps.mkdir.assert_not_called()

    async def test_run_returns_self_juror_report_path_and_brief(self):
        launched = await self.run_mixed_jury()
        [row] = launched["self"]
        group = jury.group_id(launched["plan_id"], "read")
        path = self.deps.data_dir.resolve() / "jobs" / group / "inputs" / f"{row['member']}-self.md"
        self.assertEqual(row["report_path"], str(path))
        self.assertTrue(path.parent.is_dir())
        self.assertIn("Apart from creating the report specified under Output", row["brief"])
        self.assertIn(f"## Output\nThree bullets.\nWhen you finish, also write your final report, "
                      f"exactly as you return it, as UTF-8 to `{path}`; it is the only file "
                      "you may create outside the system temp folder.", row["brief"])

    async def test_run_creates_one_worktree_per_writer_in_non_git_folder(self):
        root = self.use_git()
        (root / "owned.txt").write_text("initial")
        result = await self.run_plan(writer(root, "first"), writer(root, "second",
                                     pin="self", needs=["edit", "session_tools"]))
        [job] = result["jobs"]
        [self_job] = result["self"]
        digest = sha1(str(root).encode()).hexdigest()[:10]
        for item, name in [(job, "first"), (self_job, "second")]:
            expected = f'task/{result["plan_id"]}-{name}'
            self.assertEqual(item["branch"], expected)
            path = Path(item["worktree"])
            self.assertEqual(path, self.deps.data_dir / "worktrees" / digest / expected)
            self.assertEqual((path / "owned.txt").read_text(), "initial")
        self.assertTrue((root / ".gitignore").is_file())
        self.start.assert_awaited_once()

    async def test_run_dirty_repo_uses_snapshot_base(self):
        root = self.use_git()
        (root / "owned.txt").write_text("initial")
        worktrees.ensure_repo(root)
        before_head = worktrees.git(["rev-parse", "HEAD"], root)
        (root / "owned.txt").write_text("dirty")
        (root / "untracked.txt").write_text("untracked")
        result = await self.run_plan(writer(root))
        spec = self.start.await_args.args[0]
        self.assertTrue(spec["dirty"])
        [job] = result["jobs"]
        path = Path(job["worktree"])
        self.assertEqual((path / "owned.txt").read_text(), "dirty")
        self.assertEqual((path / "untracked.txt").read_text(), "untracked")
        self.assertEqual(worktrees.git(["rev-parse", "HEAD"], path).strip(), spec["base"])
        self.assertEqual(worktrees.git(["rev-parse", "HEAD"], root), before_head)

    async def test_run_reads_repository_state_at_run_time(self):
        root = self.use_git()
        (root / "owned.txt").write_text("initial")
        worktrees.ensure_repo(root)
        plan = await self.plan(writer(root))
        self.assertTrue(plan["ok"], plan)
        self.assertFalse(plan["tasks"][0]["git"]["dirty"])
        (root / "owned.txt").write_text("second")
        worktrees.git(["add", "owned.txt"], root)
        worktrees.git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "second"], root)
        advanced = worktrees.git(["rev-parse", "HEAD"], root).strip()
        (root / "late.txt").write_text("late")
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertTrue(result["ok"], result)
        spec = self.start.await_args.args[0]
        self.assertTrue(spec["dirty"])
        path = Path(result["jobs"][0]["worktree"])
        self.assertEqual((path / "owned.txt").read_text(), "second")
        self.assertEqual((path / "late.txt").read_text(), "late")
        self.assertNotEqual(worktrees.git(["rev-parse", "HEAD"], path).strip(), "")
        self.assertEqual(worktrees.git(["rev-parse", "HEAD~1"], path).strip(), advanced)

    async def test_run_rescans_inputs_changed_after_planning(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        notes = Path(folder.name) / "notes.md"
        notes.write_text("nothing secret", encoding="utf-8")
        plan = await self.plan(task("late", inputs=[str(notes)], cwd=folder.name))
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(self.plans[plan["plan_id"]]["raw_tasks"][0]["needs"], ["read"])
        notes.write_text("key sk-ant-api03-" + "x" * 30, encoding="utf-8")
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertTrue(result["ok"], result)
        self.assertTrue(any(w.startswith("PRIVATE_DATA_ADDED: late: ") for w in result["warnings"]))
        lane = result["jobs"][0]["lane"] if result["jobs"] else result["self"][0]["lane"]
        self.assertTrue(lane.startswith(("claude", "self")), lane)
        self.assertNotIn("sk-ant", json.dumps(result["warnings"]))

    async def test_run_jury_writers_share_base_and_have_member_branches(self):
        self.use_job_store()
        root = Path.cwd()
        self.deps.repo_root.return_value = root
        self.deps.ensure_repo.return_value = {"root": root}
        self.deps.base_for_worktrees.return_value = {"base": "sha", "dirty": True}
        self.deps.add_worktree.side_effect = lambda root, base, branch, parent: parent / branch
        result = await self.run_plan(writer(root, jury=2, pin=""))
        self.assertEqual([j["member"] for j in result["jobs"]], [1, 2])
        self.assertEqual([j["branch"] for j in result["jobs"]],
                         [f'task/{result["plan_id"]}-write-m1', f'task/{result["plan_id"]}-write-m2'])
        self.deps.base_for_worktrees.assert_called_once_with(root)

    async def test_run_repo_too_large_passes_in_place_writer_to_start_job(self):
        cwd = Path.cwd()
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        result = await self.run_plan(writer(cwd))
        self.assertIn(f"REPO_TOO_LARGE: writers in {cwd} run one after another", result["warnings"])
        spec = self.start.await_args.args[0]
        self.assertEqual((spec["cwd"], spec["worktree"], spec["done"]),
                         (str(cwd), "", "run tests"))
        self.deps.add_worktree.assert_not_called()
        fields = await dispatch.after_job(self.record(), self.deps)
        self.assertTrue(fields["checks"]["passed"])
        self.deps.commit_all.assert_not_called()
        self.deps.run_done.assert_called_once_with("run tests", cwd)

    async def test_run_repo_too_large_refuses_a_self_writer(self):
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        plan = await self.plan(writer(Path.cwd(), pin="self", needs=["edit", "session_tools"]))
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertEqual(result["error"], "DISPATCH_FAILED")
        self.assertFalse(result["self"])
        self.start.assert_not_awaited()

    async def test_run_reroutes_when_level_changes(self):
        plan = await self.plan(task())
        self.report["departments"]["codex"]["level"] = "blocked"
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        [change] = result["rerouted"]
        [job] = result["jobs"]
        self.assertEqual(change["task_id"], "read")
        self.assertEqual(change["from"], "codex/read-only")
        self.assertEqual(change["to"], job["lane"])
        self.assertTrue(change["why"])

    async def test_no_lane_on_reroute_leaves_plan_retryable(self):
        plan = await self.plan(task(pin="codex"))
        plan_id = plan["plan_id"]
        self.report["departments"]["codex"]["level"] = "blocked"
        first = await dispatch.run_dispatch(plan_id, self.deps)
        self.assertEqual(first["error"], "NO_LANE")
        self.deps.mark_started.assert_not_called()
        self.report["departments"]["codex"]["level"] = "normal"
        retry = await dispatch.run_dispatch(plan_id, self.deps)
        self.assertTrue(retry["ok"], retry)
        self.start.assert_awaited_once()

    async def test_unexpected_workspace_error_keeps_other_jobs(self):
        cwd = Path.cwd()
        plan = await self.plan(task("first"), writer(cwd, "broken"), task("last"))
        self.deps.ensure_repo.side_effect = ValueError("different Windows drive")
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertEqual(result["error"], "DISPATCH_FAILED")
        self.assertEqual([j["task_id"] for j in result["jobs"]], ["first", "last"])
        self.assertIn("WORKTREE_FAILED: broken: different Windows drive", result["warnings"])
        self.assertTrue(result["wait_command"].endswith(f'job-1 job-2 --all --data-dir "{self.data}"'))

    async def test_run_reports_current_routing_warnings(self):
        plan = await self.plan(task())
        self.assertIn("self lane ranked last: Max level unknown; give legwork to departments or haiku/sonnet self workers, not your own model", plan["warnings"])
        self.assertFalse(any(w.startswith("self lane ranked last") for row in plan["tasks"] for w in row["warnings"]))
        own_usage = '[{"label": "5-hour", "percentUsed": 20}]'
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps, own_usage=own_usage)
        self.assertNotIn("self lane ranked last: Max level unknown; give legwork to departments or haiku/sonnet self workers, not your own model", result["warnings"])
        self.deps.own_usage.assert_called_with(own_usage)

    async def test_run_partial_launch_failure_keeps_wait_for_started_jobs(self):
        plan = await self.plan(task("a"), task("b"))
        self.start.side_effect = ["live-job", RuntimeError("launch failed")]
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertEqual(result["error"], "DISPATCH_FAILED")
        self.assertEqual([j["job_id"] for j in result["jobs"]], ["live-job"])
        self.assertTrue(result["wait_command"].endswith(f'live-job --all --data-dir "{self.data}"'))
        self.assertIn("START_JOB_FAILED: b: launch failed", result["warnings"])

    async def test_wait_command_names_a_custom_data_dir_only(self):
        plan = await self.plan(task("a"))
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertIn(f'--data-dir "{self.data}"', result["wait_command"])
        plan = await self.plan(task("b"))
        self.deps.data_dir = Path("data")
        with patch.object(dispatch, "_WAIT_SCRIPT", Path.cwd() / "bridge_wait.py"):
            result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertTrue(result["wait_command"])
        self.assertNotIn("--data-dir", result["wait_command"])

    async def test_run_twice_refused(self):
        result = await self.run_plan(task())
        again = await dispatch.run_dispatch(result["plan_id"], self.deps)
        self.assertEqual(again["error"], "PLAN_ALREADY_RUN")
        self.start.assert_awaited_once()

    async def test_run_expired_plan_refused(self):
        plan = await self.plan(task())
        self.now += plans.PLAN_TTL_SECONDS + 1
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps)
        self.assertEqual(result["error"], "PLAN_EXPIRED")
        self.deps.mark_started.assert_not_called()
        self.start.assert_not_awaited()

    async def test_skip_and_pin_overrides(self):
        result = await self.run_plan(task("a"), task("b"),
                                     overrides={"a": "skip", "b": {"pin": "claude"}})
        [job] = result["jobs"]
        self.assertEqual((job["task_id"], job["lane"]), ("b", "claude/read"))
        self.start.assert_awaited_once()

    async def test_run_rejects_invalid_override_without_consuming_plan(self):
        plan = await self.plan(task())
        result = await dispatch.run_dispatch(plan["plan_id"], self.deps,
                                             overrides={"read": {"pin": "typo"}})
        self.assertEqual(result["error"], "INVALID_OVERRIDES")
        self.deps.mark_started.assert_not_called()

    async def test_stale_own_usage_restricts_self(self):
        self.deps.own_usage.return_value = None
        result = await self.plan(task(), task("session", needs=["session_tools"]))
        self.assertEqual([t["lane"] for t in result["tasks"]], ["codex/read-only", "self"])
        self.assertIn("self lane ranked last: Max level unknown; give legwork to departments or haiku/sonnet self workers, not your own model", result["warnings"])
        self.deps.own_usage.assert_called_once_with("")
        self.deps.budget_report.assert_called_once_with(None)

    async def test_start_spacing_applies_across_modes_of_same_department(self):
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        result = await self.run_plan(task("a", pin="antigravity"),
                                     writer(Path.cwd(), "b", pin="antigravity"))
        self.assertEqual([job["lane"] for job in result["jobs"]],
                         ["antigravity/plan", "antigravity/accept-edits"])
        self.deps.sleep.assert_awaited_once_with(5.0)

    def record(self, **fields):
        spec = self.start.await_args.args[0]
        return {**spec, "job_id": "job-1", "started_at": self.now - 10,
                "finished_at": None, "result": {"ok": True}, **fields}

    async def test_continuation_commit_message_uses_note(self):
        tree = Path.cwd()
        base = {"task_id": "write", "worktree": str(tree), "cwd": str(tree), "base": "b",
                "branch": "task/x", "owned_paths": [], "continued_from": "job-a"}
        for note, expected in (("Finish the tests.\nMore.", "Finish the tests."), ("", "continuation")):
            self.deps.commit_all.reset_mock()
            dispatch._worktree_changes({**base, "continuation_note": note}, {"goal": "Original goal"}, self.deps)
            self.deps.commit_all.assert_called_once_with(tree, f"task write (continued): {expected}")

    async def test_commit_subject_uses_first_sentence_and_truncates(self):
        tree = Path.cwd()
        base = {"task_id": "write", "worktree": str(tree), "cwd": str(tree), "base": "b",
                "branch": "task/x", "owned_paths": []}
        long_part = "word " * 30
        cut = ("Write 1. slugify and 7. palindrom " + long_part)[:72].rsplit(" ", 1)[0] + "…"
        cases = (
            ({}, "Write 1. slugify. Then more. And more.", "task write: Write 1. slugify."),
            ({}, "Write 1. slugify and 7. palindrom " + long_part + "done. Next.", f"task write: {cut}"),
            ({"continued_from": "job-a", "continuation_note": "Finish the tests. Then more."},
             "g", "task write (continued): Finish the tests."),
            ({"continued_from": "job-a", "continuation_note": "Write 1. slugify and 7. palindrom " + long_part},
             "g", f"task write (continued): {cut}"),
        )
        for extra, goal, expected in cases:
            self.deps.commit_all.reset_mock()
            dispatch._worktree_changes({**base, **extra}, {"goal": goal}, self.deps)
            self.deps.commit_all.assert_called_once_with(tree, expected)
            self.assertLessEqual(len(expected.split(": ", 1)[1]), 73)

    async def test_after_job_skips_failed_and_cancelled_jobs(self):
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        await self.run_plan(writer(Path.cwd()))
        self.deps.run_done.return_value = CheckResult(False, 1, False, 0.1, "failed")
        for error in ("WORKER_ERROR", "CANCELLED"):
            with self.subTest(error=error):
                fields = await dispatch.after_job(self.record(result={"ok": False, "error": error}), self.deps)
                self.assertEqual(fields, {})
        self.deps.run_done.assert_not_called()
        self.deps.fix_round.assert_not_awaited()
        self.deps.refresh_quota.assert_not_awaited()

    async def test_summary_job_started_once(self):
        self.use_job_store()
        self.costs.estimate.side_effect = lambda dept, *_: (
            0.001 if dept == "antigravity" else 0.02, 0.001)
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        plan = plans.load_plan(data, launched["plan_id"], self.now)
        group = plan["jury_groups"]["read"]
        self.assertEqual(group["group_id"], jury.group_id(launched["plan_id"], "read"))
        self.assertEqual([m["job_id"] for m in group["members"]], [first, last])
        await self.finish_member(first, "a" * 8000)
        self.assertEqual(self.start.await_count, 2)
        record = jobstore.read_job(data, last)
        start = self.start.side_effect

        async def yielding_start(spec):
            await asyncio.sleep(0)
            return start(spec)

        self.start.side_effect = yielding_start
        _, repeated = await asyncio.gather(
            self.finish_member(last, "b"),
            dispatch.after_job({**record, "result": {"ok": True, "output": "b"}}, self.deps),
        )
        self.assertEqual(repeated["jury_summary_job_id"], "job-3")
        self.assertEqual(self.start.await_count, 3)
        for job_id in (first, last):
            self.assertEqual(jobstore.read_job(data, job_id)["jury_summary_job_id"], "job-3")
        summary = self.start.await_args.args[0]
        self.assertEqual((summary["agent"], summary["mode"]), ("antigravity", "plan"))
        self.assertIn(jury.SUMMARY_OUTPUT, summary["prompt"])

    async def test_short_outputs_left_to_orchestrator(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        ids = [row["job_id"] for row in launched["jobs"]]
        for job_id in ids:
            await self.finish_member(job_id, "a" * 4000)
        self.assertEqual(self.start.await_count, 2)
        for job_id in ids:
            self.assertEqual(jobstore.read_job(self.deps.data_dir, job_id)["jury_summary"], "orchestrator")

    async def test_summary_starts_when_self_report_puts_total_above_threshold(self):
        launched = await self.run_mixed_jury()
        [row] = launched["self"]
        report = Path(row["report_path"])
        report.write_text("é", encoding="utf-8")
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * (jury.SUMMARY_THRESHOLD_CHARS - 1))
        self.assertEqual(self.start.await_count, 2)
        await self.finish_member(last, "b")
        self.assertEqual(self.start.await_count, 3)
        summary = self.start.await_args.args[0]
        self.assertIn(f"- {report}", summary["prompt"])
        self.assertEqual(report.read_text(encoding="utf-8"), "é")
        for job_id in (first, last):
            self.assertEqual(jobstore.read_job(self.deps.data_dir, job_id)["jury_summary_job_id"],
                             "job-3")

    async def test_summary_left_to_orchestrator_when_self_report_is_missing(self):
        launched = await self.run_mixed_jury()
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * jury.SUMMARY_THRESHOLD_CHARS)
        await self.finish_member(last, "b")
        self.assertEqual(self.start.await_count, 2)
        for job_id in (first, last):
            self.assertEqual(jobstore.read_job(self.deps.data_dir, job_id)["jury_summary"],
                             "orchestrator")

    async def test_ask_mode_only_suggests(self):
        self.deps.auto_continue = "ask"
        await self.run_plan(task())
        fields = await dispatch.after_job(self.record(result={"ok": False, "error": "QUOTA_EXHAUSTED"}),
                                          self.deps)
        self.assertEqual(fields, {"continue_suggested": True})
        self.assertEqual(self.start.await_count, 1)

    async def test_failed_checks_never_auto_continue(self):
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        await self.run_plan(writer(Path.cwd()))
        self.deps.run_done.return_value = CheckResult(False, 1, False, 0.1, "failed")
        self.deps.list_jobs.return_value = [self.record(job_id="earlier", status="failed",
                                                       result={"ok": False, "error": "WORKER_ERROR"})]
        fields = await dispatch.after_job(self.record(), self.deps)
        self.assertFalse(fields["checks"]["passed"])
        self.assertEqual(fields["fix_job_id"], "fix-id")
        self.assertNotIn("continued_by", fields)
        self.assertNotIn("continue_suggested", fields)
        self.assertEqual(self.start.await_count, 1)

    async def test_after_job_commits_checks_and_fixes_once(self):
        root = self.use_git()
        nested = root / "Alt Klasör"
        nested.mkdir()
        (nested / "owned.txt").write_text("before")
        worktrees.ensure_repo(root)
        await self.run_plan(writer(nested))
        record = self.record()
        original = deepcopy(record)
        path = Path(record["worktree"])
        self.assertEqual(Path(record["cwd"]), path / nested.name)
        (path / nested.name / "owned.txt").write_text("after")
        self.deps.run_done.return_value = CheckResult(False, 1, False, 0.01, "test failed")
        self.now += plans.PLAN_TTL_SECONDS + 1
        result = await dispatch.after_job(record, self.deps)
        self.assertEqual(result["fix_job_id"], "fix-id")
        self.assertEqual(result["outside_owned"], [])
        self.assertIn("owned.txt", result["diff_stat"])
        self.assertFalse(result["checks"]["passed"])
        self.assertEqual(record, original)
        self.deps.run_done.assert_called_once_with("run tests", path / nested.name)
        self.deps.fix_round.assert_awaited_once_with(record, "test failed")
        self.assertEqual(worktrees.git(["log", "-1", "--format=%s"], path).strip(),
                         "task write: Implement the change.")

        self.deps.fix_round.reset_mock()
        fix = await dispatch.after_job(dict(record, fix_round=1), self.deps)
        self.assertNotIn("fix_job_id", fix)
        self.deps.fix_round.assert_not_awaited()

    async def test_after_job_outside_owned_warning(self):
        cwd = Path.cwd()
        self.deps.repo_root.return_value = cwd
        self.deps.ensure_repo.return_value = {"root": cwd}
        self.deps.base_for_worktrees.return_value = {"base": "sha", "dirty": False}
        self.deps.add_worktree.return_value = cwd / "worktree"
        await self.run_plan(writer(cwd / "nested"))
        self.deps.changed_files.return_value = ["nested/owned.txt", "owned.txt", "nested/extra.txt"]
        result = await dispatch.after_job(self.record(), self.deps)
        self.assertEqual(result["outside_owned"], ["owned.txt", "nested/extra.txt"])
        self.assertIn("nested/extra.txt", " ".join(result["warnings"]))

    async def test_after_job_normalizes_owned_paths_from_original_repo(self):
        root = Path.cwd()
        self.deps.repo_root.return_value = root
        self.deps.ensure_repo.return_value = {"root": root}
        self.deps.base_for_worktrees.return_value = {"base": "sha", "dirty": False}
        self.deps.add_worktree.return_value = root / "worktree"
        await self.run_plan(writer(root / "nested", owned_paths=[
            str(root / "docs" / ".." / "src"), "../tests/*.py", "../../outside.txt",
        ]))
        spec = self.start.await_args.args[0]
        self.assertIn("- ../src\n", spec["prompt"])
        self.assertNotIn(str(root / "docs" / ".." / "src"), spec["prompt"])
        self.deps.changed_files.return_value = ["src/owned.py", "tests/test_owned.py", "extra.txt", "outside.txt"]
        result = await dispatch.after_job(self.record(), self.deps)
        self.assertEqual(result["outside_owned"], ["extra.txt", "outside.txt"])

    async def test_after_job_observes_cost_with_share(self):
        await self.run_plan(task(size="L"))
        record = self.record()
        self.deps.refresh_quota.return_value = {"left_5h": 0.6, "left_week": 0.55}
        self.deps.list_jobs.return_value = [
            record,
            {"job_id": "job-2", "agent": "codex", "started_at": self.now - 5},
            {"job_id": "job-3", "agent": "claude", "started_at": self.now - 5},
            {"job_id": "job-4", "agent": "codex", "started_at": self.now + 1},
            {"job_id": "job-5", "agent": "codex", "started_at": self.now - 1000,
             "status": "lost"},
        ]
        result = await dispatch.after_job(record, self.deps)
        self.deps.refresh_quota.assert_awaited_once_with("codex")
        self.costs.observe.assert_called_once()
        key, model, size, delta_5h, delta_week, share = self.costs.observe.call_args.args
        self.assertEqual((key, model, size, share), ("codex", "", "L", 0.5))
        self.assertAlmostEqual(delta_5h, 0.2)
        self.assertAlmostEqual(delta_week, 0.05)
        self.costs.save.assert_called_once_with(self.data / "costs.json")
        self.assertIsNone(result["checks"])
        self.deps.run_done.assert_not_called()

    async def test_after_job_quota_refresh_failure_preserves_checks(self):
        self.deps.ensure_repo.side_effect = worktrees.RepoTooLarge()
        await self.run_plan(writer(Path.cwd()))
        self.deps.refresh_quota.side_effect = TimeoutError("quota read timed out")
        fields = await dispatch.after_job(self.record(), self.deps)
        self.assertTrue(fields["checks"]["passed"])
        self.assertIn("COST_OBSERVATION_FAILED: quota read timed out", fields["warnings"])
        self.costs.save.assert_not_called()

    async def test_auto_continue_chain_is_limited_and_infra_excludes_department(self):
        self.use_job_store()
        await self.run_plan(task())
        failure = {"ok": False, "error": "WORKER_ERROR"}
        first = self.record(job_id="job-a", status="failed", result=failure, started_at=self.now - 30)
        second = self.record(job_id="job-b", status="failed", result=failure, started_at=self.now - 20,
                             continued_from="job-a", auto_continued=True)
        self.deps.list_jobs = Mock(return_value=[first, second])
        third = self.record(job_id="job-c", result=failure, continued_from="job-b", auto_continued=True)
        fields = await dispatch.after_job(third, self.deps)
        self.assertNotIn("continued_by", fields)
        self.assertTrue(fields["warnings"][0].startswith("AUTO_CONTINUE_LIMIT"))
        self.assertEqual(self.start.await_count, 1)

        self.deps.list_jobs = Mock(return_value=[first])
        failed = self.record(result=failure, continued_from="job-a", auto_continued=True)
        fields = await dispatch.after_job(failed, self.deps)
        self.assertEqual(fields, {"continued_by": "job-2"})
        self.assertNotEqual(self.start.await_args.args[0]["agent"], failed["agent"])
        self.assertTrue(self.start.await_args.args[0]["auto_continued"])

    async def started_job(self, **fields):
        self.use_job_store()
        await self.run_plan(task(**fields.pop("task", {})))
        job_id = "job-1"
        jobstore.update_job(self.deps.data_dir, job_id, {"status": "failed", **fields})
        return job_id

    async def test_continue_follows_chain_past_cancelled_job(self):
        a = await self.started_job()
        first = await dispatch.continue_job(a, self.deps, to="codex")
        b = first["job_id"]
        jobstore.update_job(self.deps.data_dir, b, {"status": "cancelled"})
        result = await dispatch.continue_job(a, self.deps, to="claude")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["followed_chain"], f"{a} -> {b}")
        self.assertEqual(self.start.await_args.args[0]["continued_from"], b)
        self.assertEqual(self.start.await_args.args[0]["agent"], "claude")

    async def test_continue_reports_running_latest_in_chain(self):
        a = await self.started_job()
        b = (await dispatch.continue_job(a, self.deps))["job_id"]
        result = await dispatch.continue_job(a, self.deps)
        self.assertEqual((result["error"], result["continued_by"], result["latest"]),
                         ("JOB_ALREADY_CONTINUED", b, b))
        self.assertIn(b, result["hint"])

    async def test_pin_carries_to_automatic_continuation(self):
        a = await self.started_job()
        y = (await dispatch.continue_job(a, self.deps, to="claude"))["job_id"]
        self.assertEqual(self.start.await_args.args[0]["pinned_department"], "claude")
        record = {**jobstore.read_job(self.deps.data_dir, y),
                  "result": {"ok": False, "error": "QUOTA_EXHAUSTED"}}
        self.deps.cooldowns.return_value = frozenset({"claude"})
        (self.deps.data_dir / "cooldowns.json").write_text(json.dumps(
            {"claude": {"until": self.now + 3600}}), encoding="utf-8")
        before = self.start.await_count
        fields = await dispatch.after_job(record, self.deps)
        self.assertEqual(self.start.await_count, before)
        self.assertNotIn("continued_by", fields)
        warning = fields["warnings"][0]
        self.assertTrue(warning.startswith("AUTO_CONTINUE_SKIPPED: pinned to claude, which is out of quota until "))
        self.assertIn(f'continue_job("{y}")', warning)

    async def test_dispatch_pin_is_only_a_routing_preference(self):
        self.use_job_store()
        await self.run_plan(task(), overrides={"read": {"pin": "claude"}})
        self.assertEqual(self.start.await_args.args[0]["agent"], "claude")
        self.assertNotIn("pinned_department", self.start.await_args.args[0])

    async def test_auto_stays_on_own_department(self):
        # Another department ranks better, so only the stay logic keeps the job on claude.
        self.report["departments"]["claude"] = department("normal", left=0.5)
        self.report["departments"]["codex"] = department("spend", left=0.99, pace=3.0)
        a = await self.started_job()
        jobstore.update_job(self.deps.data_dir, a, {"agent": "claude"})
        result = await dispatch.continue_job(a, self.deps, note="Scope changed.")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.start.await_args.args[0]["agent"], "claude")
        self.assertNotIn("pinned_department", self.start.await_args.args[0])

    async def test_auto_leaves_own_department_when_cooling_down(self):
        self.report["departments"]["claude"] = department("normal", left=0.5)
        self.report["departments"]["codex"] = department("spend", left=0.99)
        a = await self.started_job()
        jobstore.update_job(self.deps.data_dir, a, {"agent": "claude"})
        self.deps.cooldowns.return_value = frozenset({"claude"})
        result = await dispatch.continue_job(a, self.deps)
        self.assertTrue(result["ok"], result)
        self.assertNotEqual(self.start.await_args.args[0]["agent"], "claude")

    async def test_chain_of_three_follows_to_newest_job(self):
        a = await self.started_job()
        b = (await dispatch.continue_job(a, self.deps))["job_id"]
        jobstore.update_job(self.deps.data_dir, b, {"status": "failed"})
        c = (await dispatch.continue_job(b, self.deps))["job_id"]
        jobstore.update_job(self.deps.data_dir, c, {"status": "done"})
        result = await dispatch.continue_job(a, self.deps)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["followed_chain"], f"{a} -> {b} -> {c}")
        self.assertEqual(self.start.await_args.args[0]["continued_from"], c)

    async def test_concurrent_continue_loser_gets_latest_and_hint(self):
        a = await self.started_job()
        results = await asyncio.gather(dispatch.continue_job(a, self.deps),
                                       dispatch.continue_job(a, self.deps))
        winner, loser = sorted(results, key=lambda r: not r["ok"])
        self.assertTrue(winner["ok"], winner)
        self.assertEqual(loser["error"], "JOB_ALREADY_CONTINUED")
        self.assertEqual((loser["continued_by"], loser["latest"]), (winner["job_id"],) * 2)
        self.assertIn("still running", loser["hint"])
        self.assertEqual(self.start.await_count, 2)

    async def pinned_failure(self, error, earlier_error=None, **dept_levels):
        a = await self.started_job()
        jobstore.update_job(self.deps.data_dir, a, {
            "result": {"ok": False, "error": earlier_error or error}, "started_at": self.now - 100})
        y = (await dispatch.continue_job(a, self.deps, to="claude"))["job_id"]
        for name, level in dept_levels.items():
            self.report["departments"][name] = department(level)
        record = {**jobstore.read_job(self.deps.data_dir, y), "result": {"ok": False, "error": error}}
        before = self.start.await_count
        return y, before, await dispatch.after_job(record, self.deps)

    async def test_pinned_job_continues_on_same_department_after_infra_failure(self):
        _, before, fields = await self.pinned_failure("WORKER_ERROR")
        self.assertEqual(self.start.await_count, before + 1)
        self.assertEqual(self.start.await_args.args[0]["agent"], "claude")
        self.assertEqual(self.start.await_args.args[0]["pinned_department"], "claude")
        self.assertIn("continued_by", fields)

    async def test_pinned_job_skips_when_department_blocked(self):
        _, before, fields = await self.pinned_failure("WORKER_ERROR", claude="blocked")
        self.assertEqual(self.start.await_count, before)
        self.assertIn("pinned to claude, which is blocked", fields["warnings"][0])

    async def test_pinned_without_capability_is_a_failure_not_a_skip(self):
        a = await self.started_job()
        y = (await dispatch.continue_job(a, self.deps, to="claude"))["job_id"]
        jobstore.update_job(self.deps.data_dir, y, {"needs": ["read", "no_such_capability"]})
        record = {**jobstore.read_job(self.deps.data_dir, y), "result": {"ok": False, "error": "WORKER_ERROR"}}
        fields = await dispatch.after_job(record, self.deps)
        self.assertNotIn("AUTO_CONTINUE_SKIPPED", " ".join(fields.get("warnings", [])))

    async def test_skip_message_reads_namespaced_antigravity_cooldown(self):
        self.use_job_store()
        (self.deps.data_dir / "cooldowns.json").write_text(json.dumps(
            {"antigravity:gemini": {"until": self.now + 3600}}), encoding="utf-8")
        text = dispatch._skipped({"job_id": "j"}, "antigravity", "cooling down", self.deps)["warning"]
        self.assertRegex(text, r"cooling down until \d\d:\d\d;")

    def test_fix_round_keeps_pinned_department(self):
        import server
        self.assertIn("pinned_department", server._JOB_SPEC_KEYS)

    async def test_continued_member_hands_jury_slot_to_new_job(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        record = {**jobstore.read_job(data, first), "result": {"ok": False, "error": "QUOTA_EXHAUSTED"}}
        with patch.object(dispatch, "_finish_jury", wraps=dispatch._finish_jury) as finish:
            fields = await dispatch.after_job(record, self.deps)
        finish.assert_not_awaited()
        self.assertEqual(fields, {"continued_by": "job-3"})
        jobstore.update_job(data, first, {**fields, "status": "failed"})
        group = plans.load_plan(data, launched["plan_id"], self.now)["jury_groups"]["read"]
        self.assertEqual([m["job_id"] for m in group["members"]], ["job-3", last])
        await self.finish_member(last, "short")
        self.assertNotIn("jury_summary", jobstore.read_job(data, last))
        await self.finish_member("job-3", "short")
        for job_id in ("job-3", last):
            self.assertEqual(jobstore.read_job(data, job_id)["jury_summary"], "orchestrator")

    # -- fix22: a failed juror is replaced once; too few reports degrade the jury; a newer report restarts it
    async def fail_member(self, job_id, result):
        data = self.deps.data_dir
        record = jobstore.read_job(data, job_id)
        fields = await dispatch.after_job({**record, "result": result}, self.deps)
        jobstore.write_result(data, job_id, result)
        jobstore.update_job(data, job_id, {**fields, "status": "failed" if not result.get("ok") else "done",
                                           "result_summary": {"ok": result.get("ok"), "error": result.get("error")}})
        return fields

    async def test_failed_juror_is_replaced_once_and_summary_waits_for_it(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        failed_agent = jobstore.read_job(data, first)["agent"]
        fields = await self.fail_member(first, {"ok": False, "error": "WORKER_ERROR",
                                                "detail": "agy stopped without a result event"})
        self.assertEqual(fields["jury_replaced_by"], "job-3")
        self.assertTrue(any(w.startswith("JURY_MEMBER_REPLACED: member 1") for w in fields["warnings"]))
        spec = self.start.await_args.args[0]
        self.assertEqual(spec["prompt"], jobstore.read_job(data, first)["prompt"])
        self.assertNotEqual(spec["agent"], failed_agent)
        self.assertEqual((spec["member"], spec["jury_replacement_for"]), (1, first))
        slot = plans.load_plan(data, launched["plan_id"], self.now)["jury_groups"]["read"]["members"][0]
        self.assertEqual((slot["job_id"], slot["department"]), ("job-3", spec["agent"]))
        self.assertEqual(slot["failed"][0]["job_id"], first)
        self.assertTrue(slot["failed"][0]["error"].startswith("WORKER_ERROR"))
        await self.finish_member(last, "b" * 5000)
        self.assertEqual(self.start.await_count, 3)
        self.assertNotIn("jury_summary_job_id", jobstore.read_job(data, last))
        await self.finish_member("job-3", "a" * 5000)
        self.assertEqual(self.start.await_count, 4)
        summary = self.start.await_args.args[0]
        self.assertEqual(summary["jury_summary_members"], ["job-3", last])
        inputs = jobstore.job_dir(data, jury.group_id(launched["plan_id"], "read")) / "inputs"
        texts = sorted(p.read_text(encoding="utf-8")[:1] for p in inputs.glob("*.md"))
        self.assertEqual(texts, ["a", "b"])
        for job_id in ("job-3", last):
            self.assertEqual(jobstore.read_job(data, job_id)["jury_summary_job_id"], "job-4")

    async def test_empty_juror_report_is_replaced(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        first = launched["jobs"][0]["job_id"]
        fields = await self.fail_member(first, {"ok": True, "output": "  \n"})
        self.assertEqual(fields["jury_replaced_by"], "job-3")
        self.assertIn("EMPTY_OUTPUT", " ".join(fields["warnings"]))

    async def test_replacement_that_fails_degrades_jury_without_summary(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.fail_member(first, {"ok": False, "error": "WORKER_ERROR", "detail": "stopped"})
        await self.finish_member(last, "b" * 9000)
        fields = await self.fail_member("job-3", {"ok": False, "error": "TIMEOUT"})
        self.assertNotIn("jury_replaced_by", fields)
        self.assertEqual(self.start.await_count, 3)
        self.assertEqual(fields["jury_summary"], "degraded")
        error = fields["jury_summary_error"]
        self.assertTrue(error.startswith("JURY_DEGRADED: 1 usable report(s)"), error)
        for text in (first, "WORKER_ERROR: stopped", "job-3", "TIMEOUT"):
            self.assertIn(text, error)
        report = fields["jury_degraded"]["usable_reports"]
        self.assertEqual(len(report), 1)
        self.assertIn(f"read {report[0]}", error)
        self.assertEqual(Path(report[0]).read_text(encoding="utf-8"), "b" * 9000)
        self.assertEqual([f["job_id"] for f in fields["jury_degraded"]["failed"]], [first, "job-3"])
        self.assertEqual(jobstore.read_job(data, last)["jury_summary"], "degraded")
        self.assertEqual(plans.load_plan(data, launched["plan_id"], self.now)["jury_summaries"]["read"],
                         fields)

    async def test_cancelled_juror_is_not_replaced(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        fields = await self.fail_member(launched["jobs"][0]["job_id"], {"ok": False, "error": "CANCELLED"})
        self.assertNotIn("jury_replaced_by", fields)
        self.assertEqual(self.start.await_count, 2)

    async def test_continued_juror_report_restarts_the_summary(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * 5000)
        await self.finish_member(last, "b" * 5000)
        self.assertEqual(jobstore.read_job(data, last)["jury_summary_job_id"], "job-3")
        jobstore.update_job(data, "job-3", {"status": "done"})
        continued = await dispatch.continue_job(first, self.deps, note="Check the tariff again.")
        self.assertTrue(continued["ok"], continued)
        self.assertEqual(continued["job_id"], "job-4")
        await self.finish_member("job-4", "c" * 5000)
        self.assertEqual(self.start.await_count, 5)
        summary = self.start.await_args.args[0]
        self.assertEqual(summary["jury_summary_members"], ["job-4", last])
        group = jury.group_id(launched["plan_id"], "read")
        inputs = jobstore.job_dir(data, group) / "inputs"
        texts = sorted(p.read_text(encoding="utf-8")[:1] for p in inputs.glob("*.md"))
        self.assertEqual(texts, ["b", "c"])
        for job_id in ("job-4", last):
            self.assertEqual(jobstore.read_job(data, job_id)["jury_summary_job_id"], "job-5")
        plan = plans.load_plan(data, launched["plan_id"], self.now)
        self.assertEqual(plan["jury_summaries"]["read"], {"jury_summary_job_id": "job-5"})
        # A second finish of the same continuation does not start a third summary.
        await dispatch._finish_jury(launched["plan_id"], "read", self.deps)
        self.assertEqual(self.start.await_count, 5)

    async def test_continued_juror_with_short_reports_clears_the_old_summary(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * 5000)
        await self.finish_member(last, "b" * 5000)
        continued = await dispatch.continue_job(first, self.deps)
        await self.finish_member(continued["job_id"], "short")
        self.assertEqual(self.start.await_count, 4)
        record = jobstore.read_job(data, last)
        self.assertEqual(record["jury_summary"], "orchestrator")
        self.assertIsNone(record["jury_summary_job_id"])

    async def test_job_quota_before_uses_the_models_quota_group(self):
        self.report["departments"]["antigravity"] = {
            "level": "normal", "groups": {"gemini": "normal", "third_party": "blocked"},
            "model_groups": dict(budget.DEFAULT_GROUPS), "buckets": [
                {"group": "gemini", "window_minutes": 300, "left": 0.39},
                {"group": "gemini", "window_minutes": 10080, "left": 0.27, "pace": 0.45},
                {"group": "third_party", "window_minutes": 300, "left": 0.0},
                {"group": "third_party", "window_minutes": 10080, "left": 0.9, "pace": 1.0}]}
        self.deps.manifest["departments"]["antigravity"]["models"]["S"] = "gemini-4-hydrogen-high"
        await self.run_plan(task(pin="antigravity"))
        spec = self.start.await_args.args[0]
        self.assertEqual(budget.model_group(spec["model"]), "gemini", spec["model"])
        self.assertEqual(spec["quota_before"], {"left_5h": 0.39, "left_week": 0.27})
        record = {**spec, "job_id": "job-1", "started_at": self.now - 10, "finished_at": None,
                  "result": {"ok": True, "output": "x"}}
        await dispatch.after_job(record, self.deps)
        self.deps.refresh_quota.assert_awaited_once_with("antigravity", model=spec["model"])

    def test_view_for_model_picks_the_group_view(self):
        views = dispatch.quota_views({"departments": {
            "codex": department(left=0.5),
            "antigravity": {"level": "normal", "groups": {"gemini": "normal", "third_party": "blocked"},
                            "model_groups": {"hydrogen": "gemini", "claude": "third_party"}, "buckets": [
                {"group": "gemini", "window_minutes": 300, "left": 0.39},
                {"group": "third_party", "window_minutes": 300, "left": 0.0}]}}})
        self.assertEqual(views["antigravity"].left_5h, 0.0)
        self.assertEqual(views["antigravity:third_party"].level, "blocked")
        gemini = dispatch.view_for_model(views, "antigravity", "gemini-4-hydrogen-high")
        self.assertEqual((gemini.level, gemini.left_5h), ("normal", 0.39))
        self.assertEqual(dispatch.view_for_model(views, "antigravity", "").left_5h, 0.0)
        self.assertEqual(dispatch.view_for_model(views, "antigravity", "unknown-model").left_5h, 0.0)
        self.assertEqual(dispatch.view_for_model(views, "codex", "gpt-5").left_5h, 0.5)

    def test_view_for_model_without_its_groups_buckets_reads_nothing(self):
        views = dispatch.quota_views({"departments": {"antigravity": {
            "level": "normal", "groups": {"third_party": "blocked"},
            "model_groups": {"hydrogen": "gemini", "claude": "third_party"}, "buckets": [
                {"group": "third_party", "window_minutes": 300, "left": 0.0},
                {"group": "third_party", "window_minutes": 10080, "left": 0.9}]}}})
        self.assertIsNone(dispatch.view_for_model(views, "antigravity", "gemini-4-hydrogen-high"))
        self.assertIsNone(dispatch._quota_left(dispatch.view_for_model(views, "antigravity", "gemini-4-hydrogen")))
        self.assertEqual(dispatch.view_for_model(views, "antigravity", "claude-x").left_5h, 0.0)

    # -- fix22 review: races and edge cases of the jury repair
    def stagger_starts(self):
        # Real jobs start one after another; _earlier_attempts compares start times.
        def start(spec):
            job_id = f"job-{self.start.await_count}"
            jobstore.create_job(self.deps.data_dir, {**spec, "job_id": job_id, "status": "running",
                                "started_at": self.now + self.start.await_count}, spec["prompt"])
            return job_id

        self.start.side_effect = start

    async def test_replacement_with_worker_error_degrades_without_a_third_attempt(self):
        self.use_job_store()
        self.stagger_starts()
        launched = await self.run_plan(task(jury=2))
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.fail_member(first, {"ok": False, "error": "WORKER_ERROR", "detail": "stopped"})
        await self.finish_member(last, "b" * 9000)
        fields = await self.fail_member("job-3", {"ok": False, "error": "WORKER_ERROR", "detail": "again"})
        self.assertNotIn("continued_by", fields)
        self.assertEqual(self.start.await_count, 3)
        self.assertEqual(fields["jury_summary"], "degraded")
        self.assertIn("job-3 (WORKER_ERROR: again)", fields["jury_summary_error"])

    async def test_failed_continuation_keeps_the_jurors_earlier_report(self):
        self.use_job_store()
        self.stagger_starts()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * 5000)
        await self.finish_member(last, "b" * 5000)
        jobstore.update_job(data, "job-3", {"status": "done"})
        continued = await dispatch.continue_job(first, self.deps)
        self.assertEqual(continued["job_id"], "job-4")
        fields = await self.fail_member("job-4", {"ok": False, "error": "WORKER_ERROR", "detail": "x"})
        self.assertNotIn("jury_replaced_by", fields)
        self.assertEqual(self.start.await_count, 4)
        self.assertTrue(any(w.startswith(f"JURY_MEMBER_KEPT: member 1 keeps the report of {first}")
                            for w in fields["warnings"]), fields)
        plan = plans.load_plan(data, launched["plan_id"], self.now)
        self.assertEqual(plan["jury_groups"]["read"]["members"][0]["job_id"], first)
        self.assertEqual(plan["jury_summaries"]["read"], {"jury_summary_job_id": "job-3"})
        inputs = jobstore.job_dir(data, jury.group_id(launched["plan_id"], "read")) / "inputs"
        texts = sorted(p.read_text(encoding="utf-8")[:1] for p in inputs.glob("*.md"))
        self.assertEqual(texts, ["a", "b"])
        self.assertEqual(jobstore.read_job(data, last)["jury_summary_job_id"], "job-3")

    async def test_juror_failing_while_its_sibling_launches_is_replaced(self):
        self.use_job_store()
        self.stagger_starts()
        staggered = self.start.side_effect

        async def start(spec):
            job_id = staggered(spec)
            if job_id == "job-2":
                # The first juror fails before the jury group is saved in the plan.
                await self.fail_member("job-1", {"ok": False, "error": "WORKER_ERROR", "detail": "early"})
            return job_id

        self.start.side_effect = start
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        self.assertEqual(self.start.await_count, 3)
        self.assertEqual(jobstore.read_job(data, "job-1")["jury_replaced_by"], "job-3")
        self.assertTrue(any(w.startswith("JURY_MEMBER_REPLACED: member 1") for w in launched["warnings"]),
                        launched["warnings"])
        slot = plans.load_plan(data, launched["plan_id"], self.now)["jury_groups"]["read"]["members"][0]
        self.assertEqual((slot["job_id"], slot["failed"][0]["job_id"]), ("job-3", "job-1"))
        await self.finish_member("job-2", "b" * 5000)
        await self.finish_member("job-3", "a" * 5000)
        self.assertEqual(self.start.await_count, 4)
        self.assertEqual(self.start.await_args.args[0]["jury_summary_members"], ["job-3", "job-2"])

    async def test_jurors_finishing_together_start_one_summary(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        ids = [row["job_id"] for row in launched["jobs"]]
        finished = {}
        for job_id in ids:
            # Both finalize before either job's status turns terminal.
            result = {"ok": True, "output": job_id[-1] * 5000}
            record = jobstore.read_job(data, job_id)
            finished[job_id] = (result, await dispatch.after_job({**record, "result": result}, self.deps))
        self.assertEqual(self.start.await_count, 2)
        for job_id, (result, fields) in finished.items():
            jobstore.write_result(data, job_id, result)
            jobstore.update_job(data, job_id, {**fields, "status": "done"})
            await dispatch.settle_jury(jobstore.read_job(data, job_id), self.deps)
        self.assertEqual(self.start.await_count, 3)
        for job_id in ids:
            self.assertEqual(jobstore.read_job(data, job_id)["jury_summary_job_id"], "job-3")

    async def test_legacy_plan_keeps_its_summary_and_a_restart_cancels_the_old_one(self):
        self.use_job_store()
        self.deps.cancel_job = Mock()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * 5000)
        await self.finish_member(last, "b" * 5000)
        plan = plans.load_plan(data, launched["plan_id"], self.now)
        del plan["jury_summary_members"]
        self.deps.persist_plan(data, plan)
        # A plan saved before fix22 has no member sets; a late finish keeps its summary.
        await dispatch._finish_jury(launched["plan_id"], "read", self.deps,
                                    {**jobstore.read_job(data, last), "result": {"ok": True, "output": "b" * 5000}})
        self.assertEqual(self.start.await_count, 3)
        self.deps.cancel_job.assert_not_called()
        continued = await dispatch.continue_job(first, self.deps)
        await self.finish_member(continued["job_id"], "c" * 5000)
        self.assertEqual(self.start.await_count, 5)
        self.deps.cancel_job.assert_called_once_with("job-3")
        self.assertTrue(any(w.startswith("JURY_SUMMARY_SUPERSEDED: job-3")
                            for w in jobstore.read_job(data, "job-4")["warnings"]))

    async def test_failed_writer_juror_is_not_replaced_and_degrades(self):
        self.use_job_store()
        root = Path.cwd()
        self.deps.repo_root.return_value = root
        self.deps.ensure_repo.return_value = {"root": root}
        self.deps.base_for_worktrees.return_value = {"base": "sha", "dirty": False}
        self.deps.add_worktree.side_effect = lambda root, base, branch, parent: parent / branch
        launched = await self.run_plan(writer(root, jury=2, pin=""))
        first, last = (row["job_id"] for row in launched["jobs"])
        fields = await self.fail_member(first, {"ok": False, "error": "WORKER_ERROR", "detail": "stopped"})
        self.assertNotIn("jury_replaced_by", fields)
        self.assertEqual(self.start.await_count, 2)
        fields = await self.fail_member(last, {"ok": False, "error": "TIMEOUT"})
        self.assertEqual(self.start.await_count, 2)
        self.assertEqual(fields["jury_summary"], "degraded")
        self.assertTrue(fields["jury_summary_error"].startswith("JURY_DEGRADED: 0 usable report(s)"))

    async def test_from_review_waits_for_a_running_juror_continuation(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        await self.finish_member(first, "a" * 5000)
        await self.finish_member(last, "b" * 5000)
        jobstore.update_job(data, "job-3", {"status": "done"})
        jobstore.write_result(data, "job-3", {"ok": True, "output": "summary"})
        continued = await dispatch.continue_job(first, self.deps)
        paths, issue = dispatch._review_inputs(last, self.deps)
        self.assertEqual(paths, [])
        self.assertIn("jury collection is unfinished", issue)
        self.assertIn(continued["job_id"], issue)
        await self.finish_member(continued["job_id"], "c" * 5000)
        jobstore.update_job(data, "job-5", {"status": "done"})
        jobstore.write_result(data, "job-5", {"ok": True, "output": "new summary"})
        paths, issue = dispatch._review_inputs(last, self.deps)
        self.assertEqual(issue, "")
        self.assertIn("job-5", paths[0])

    async def test_private_material_adds_private_data_with_warning(self):
        secret = "sk-ant-api03-" + "x" * 30
        by_path = task("p1", inputs=["C:\\Users\\x\\.codex\\auth.json"])
        by_note = task("p2", notes=f"key {secret}")
        known = task("p3", notes=secret, needs=["read", "private_data"])
        plan = await self.plan(by_path, by_note, known, task("clean"))
        self.assertTrue(plan["ok"], plan)
        rows = {row["task_id"]: row for row in plan["tasks"]}
        for name in ("p1", "p2"):
            self.assertIn(rows[name]["lane"].split()[0].split("/")[0], {"claude", "self"}, rows[name])
            self.assertTrue(any(w.startswith(f"PRIVATE_DATA_ADDED: {name}: ") for w in plan["warnings"]))
        self.assertNotIn(secret, json.dumps(plan["warnings"]))
        self.assertFalse(any("p3" in w or "clean" in w for w in plan["warnings"] if "PRIVATE" in w))
        saved = {t["id"]: t for t in self.plans[plan["plan_id"]]["raw_tasks"]}
        self.assertIn("private_data", saved["p1"]["needs"])
        self.assertEqual(saved["clean"]["needs"], ["read"])

    async def test_after_job_exceptions_keep_original_error_and_reach_jury(self):
        await self.run_plan(task())
        self.deps.budget_report.side_effect = RuntimeError("boom")
        failed = self.record(member=1, result={"ok": False, "error": "QUOTA_EXHAUSTED"})
        with patch.object(dispatch, "_finish_jury", AsyncMock(return_value={})) as finish:
            fields = await dispatch.after_job(failed, self.deps)
            self.assertEqual(finish.await_count, 1)
            self.assertTrue(fields["warnings"][0].startswith("AUTO_CONTINUE_FAILED"))
            self.assertNotIn("error", fields)
            with patch.object(dispatch, "_job_task", side_effect=KeyError("task")):
                fields = await dispatch.after_job(self.record(member=1), self.deps)
            self.assertEqual(finish.await_count, 2)
            self.assertTrue(fields["warnings"][0].startswith("FINALIZE_FAILED"))

    async def test_unsaved_jury_groups_still_return_started_jobs(self):
        self.deps.persist_plan = Mock(side_effect=OSError("disk full"))
        result = await self.run_plan(task(jury=2))
        self.assertEqual(len(result["jobs"]), 2)
        self.assertTrue(result["wait_command"])
        self.assertTrue(any(w.startswith("JURY_GROUPS_NOT_SAVED") for w in result["warnings"]))

    async def test_failed_summary_start_stores_failure_marker(self):
        self.use_job_store()
        launched = await self.run_plan(task(jury=2))
        data = self.deps.data_dir
        first, last = (row["job_id"] for row in launched["jobs"])
        self.start.side_effect = RuntimeError("no slot")
        await self.finish_member(first, "a" * 8000)
        await self.finish_member(last, "b")
        for job_id in (first, last):
            record = jobstore.read_job(data, job_id)
            self.assertEqual(record["jury_summary"], "failed")
            self.assertTrue(record["jury_summary_error"].startswith("JURY_SUMMARY_START_FAILED"))

