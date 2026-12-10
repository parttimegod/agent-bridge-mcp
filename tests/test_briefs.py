import unittest

from briefs import READ_ONLY_RULE, REQUIRED, Brief, parse_task, render


def writer(**kw):
    raw = {
        "id": "api-1", "goal": "Add the endpoint.", "inputs": ["a.py", "b.py"],
        "needs": ["read", "edit"], "size": "M", "output": "Summary of changes.",
        "done": "python -m unittest", "owned_paths": ["api/"], "cwd": "D:/proj",
        "contract": "CONTRACT.md",
    }
    raw.update(kw)
    return raw


def reader(**kw):
    raw = {
        "id": "r1", "goal": "Review it.", "inputs": ["x.py"], "needs": ["read"],
        "size": "S", "output": "A list of issues.", "done": "Every file is covered",
    }
    raw.update(kw)
    return raw


class BriefTests(unittest.TestCase):
    def test_complete_writer_task_parses(self):
        brief, problems, warnings = parse_task(writer())
        self.assertEqual(problems, [])
        self.assertEqual(warnings, [])
        self.assertIsInstance(brief, Brief)
        self.assertTrue(brief.writes)
        self.assertEqual(brief.needs, frozenset({"read", "edit"}))
        self.assertEqual(brief.jury, 0)

    def test_missing_fields_listed(self):
        brief, problems, _ = parse_task({"needs": ["fly"], "size": "XL", "jury": 1})
        self.assertIsNone(brief)
        names = [p.split(":")[0] for p in problems]
        self.assertEqual(names[:5], ["id", "goal", "inputs", "output", "done"])
        self.assertEqual(names[5:], ["needs", "size", "jury"])

    def test_unknown_capability_lists_valid_ones(self):
        _, problems, _ = parse_task(writer(needs=["fly"]))
        self.assertIn("needs: unknown capability fly (valid: edit, private_data, read, "
                      "session_tools, shell, tests, web)", problems)

    def test_writer_needs_owned_paths_cwd_and_single_line_done(self):
        _, problems, _ = parse_task(writer(owned_paths=[], cwd=""))
        self.assertTrue(any(p.startswith("owned_paths") for p in problems))
        self.assertTrue(any(p.startswith("cwd") for p in problems))
        _, problems, _ = parse_task(writer(done="a\nb"))
        self.assertTrue(any(p.startswith("done") for p in problems))
        _, problems, _ = parse_task(writer(done=""))
        self.assertTrue(any(p.startswith("done") for p in problems))
        _, problems, _ = parse_task(writer(id="bad id!"))
        self.assertTrue(any(p.startswith("id") for p in problems))

    def test_reader_done_is_free_text(self):
        brief, problems, _ = parse_task(reader(done="Looks right.\nAll covered."))
        self.assertEqual(problems, [])
        self.assertFalse(brief.writes)

    def test_non_string_fields_are_problems(self):
        raw = {"id": "r1", "goal": ["x"], "inputs": [], "needs": ["read"], "size": "S",
               "output": 3, "done": ["a", "b"]}
        brief, problems, _ = parse_task(raw)
        self.assertIsNone(brief)
        for name in ("goal", "output", "done"):
            self.assertIn(f"{name}: must be a string", problems)

    def test_long_goal_warns(self):
        _, _, w = parse_task(reader(goal="x" * 601))
        self.assertTrue(w)
        _, _, w = parse_task(reader(goal="One. Two. Three. Four."))
        self.assertTrue(w)

    def test_period_after_digit_does_not_add_sentences(self):
        goal = ("Read CONTRACT.md; write 1. slugify and 7. palindrom in their files. "
                "Use only the standard library. Touch nothing else.")
        _, _, w = parse_task(reader(goal=goal))
        self.assertEqual(w, [])

    def test_render_writer_and_reader(self):
        brief, _, _ = parse_task(writer())
        self.assertEqual(render(brief, worktree="D:/wt"), (
            "## Goal\nAdd the endpoint.\n\n"
            "## Inputs\n- a.py\n- b.py\n\n"
            "## Contract\nRead CONTRACT.md first and keep to its interfaces.\n\n"
            "## You own\n- api/\nChange nothing outside these paths. You are working in D:/wt. "
            "Do not stage or commit (no `git add`, no `git commit`); "
            "the bridge commits your work when you finish. "
            "Keep each file's existing line endings. "
            "Keep scratch files inside your worktree or the system temp folder; "
            "create nothing elsewhere.\n\n"
            "## Done when\n`python -m unittest` passes. The bridge runs it after you finish; "
            "run it yourself first if you can.\n\n"
            "## Output\nSummary of changes."))
        brief, _, _ = parse_task(reader())
        self.assertEqual(render(brief), (
            "## Goal\nReview it.\n\n"
            "## Inputs\n- x.py\n\n"
            "## Read-only\nChange, create or delete nothing in the working folder or the "
            "repository. The repository's .git folder counts too: no commits, stash, worktree add or "
            "`merge-tree --write-tree`. To run code, use a temporary copy such as `git archive`. "
            "Put scratch files (sample data, databases, scripts) in the system "
            "temp folder and delete them when you finish.\n\n"
            "## Done when\nAcceptance: Every file is covered\n\n"
            "## Output\nA list of issues."))

    def test_render_self_writer_report_preserves_ownership_and_worktree_rules(self):
        brief, _, _ = parse_task(writer(jury=2))
        path = "D:/bridge data/2-self.md"
        text = render(brief, worktree="D:/wt", report_path=path)
        with self.subTest(section="ownership"):
            self.assertIn("## You own\n- api/\nChange nothing outside these paths, except to "
                          "create the report specified under Output. You are working in D:/wt.", text)
            self.assertIn("Keep scratch files inside your worktree or the system temp folder.", text)
        with self.subTest(section="output"):
            self.assertIn(f"as UTF-8 to `{path}`. It is the only file you may create outside your "
                          "worktree/owned paths and the system temp folder.", text)

    def test_notes_render_after_contract_and_only_when_present(self):
        brief, _, _ = parse_task(writer(notes="Returns 404 for unknown ids."))
        self.assertIn("## Contract\nRead CONTRACT.md first and keep to its interfaces.\n\n"
                      "## Notes\nReturns 404 for unknown ids.\n\n## You own", render(brief))
        brief, _, _ = parse_task(reader(notes="Check naming."))
        self.assertIn("## Inputs\n- x.py\n\n## Notes\nCheck naming.\n\n## Read-only", render(brief))
        for make in (writer, reader):
            brief, _, _ = parse_task(make())
            self.assertNotIn("## Notes", render(brief))

    def test_read_only_section_only_for_non_writing_briefs(self):
        brief, _, _ = parse_task(reader())
        self.assertIn("## Read-only\nChange, create or delete nothing", render(brief))
        self.assertIn("system temp folder", render(brief))
        brief, _, _ = parse_task(writer())
        self.assertNotIn("## Read-only", render(brief))

    def test_writer_brief_has_commit_rule_and_reader_does_not(self):
        brief, _, _ = parse_task(writer())
        self.assertIn("the bridge commits your work", render(brief))
        self.assertIn("existing line endings", render(brief))
        brief, _, _ = parse_task(reader())
        text = render(brief)
        self.assertEqual(text.count("commit"), READ_ONLY_RULE.count("commit"))
        self.assertNotIn("the bridge commits", text)
        self.assertNotIn("line endings", render(brief))

    def test_from_review_adds_findings_section_after_inputs(self):
        brief, problems, _ = parse_task(writer(from_review="sum1", notes="N."))
        self.assertEqual(problems, [])
        self.assertEqual(brief.from_review, "sum1")
        text = render(brief)
        self.assertIn("## Inputs\n- a.py\n- b.py\n\n## Review findings\n"
                      "The inputs include a review's summary and the reviewers' full reports with their repros. "
                      "Read the reports first. The task's Notes may hold scope decisions (skip a finding, leave it to "
                      "another branch); every other finding in files you own is yours. "
                      "For each finding: reproduce it first; fix it only if it reproduces and breaks the spec; "
                      "add a test that fails before your fix. End your answer with a list of the findings "
                      "you skipped and why.\n\n## Contract", text)
        brief, _, _ = parse_task(writer())
        self.assertNotIn("## Review findings", render(brief))

    def test_from_review_must_be_a_string(self):
        _, problems, _ = parse_task(writer(from_review=5))
        self.assertIn("from_review: must be a job id string", problems)

    def test_member_note_renders_lane_section(self):
        brief, _, _ = parse_task(writer())
        self.assertNotIn("## Your lane", render(brief))
        self.assertIn("## Your lane\nYou cannot run commands", render(brief, member_note="You cannot run commands"))


if __name__ == "__main__":
    unittest.main()
