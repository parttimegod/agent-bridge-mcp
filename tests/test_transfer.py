import unittest

from transfer import INFRA_ERRORS, QUOTA_ERRORS, auto_continue_reason, continuation_brief


def rec(error=None, key="result_summary"):
    return {key: {"error": error}}


class TransferTests(unittest.TestCase):
    def test_brief_sections_and_order(self):
        events = [f"e{i}" for i in range(20)]
        text = continuation_brief("ORIG", events, ["a.py", "b.py"], "2 files changed", "NOTE")
        order = [text.index(s) for s in (
            "ORIG", "## Progress so far", "e5", "e19", "Changed files:", "- a.py", "- b.py",
            "```\n2 files changed\n```", "## Remaining work", "## Note", "NOTE")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("e4\n", text)
        self.assertIn("Finish the goal above. Keep the work already in the worktree; do not redo it.", text)

    def test_empty_parts_left_out(self):
        text = continuation_brief("ORIG", [], [], "")
        self.assertNotIn("Changed files:", text)
        self.assertNotIn("```", text)
        self.assertNotIn("## Note", text)
        self.assertIn("## Remaining work", text)

    def test_quota_error_triggers_auto(self):
        for e in QUOTA_ERRORS:
            self.assertEqual(auto_continue_reason(rec(e), []), "quota")
        self.assertEqual(auto_continue_reason(rec("COOLDOWN", "result"), []), "quota")

    def test_infra_needs_two_in_a_row(self):
        self.assertIsNone(auto_continue_reason(rec("EMPTY_OUTPUT"), []))
        self.assertIsNone(auto_continue_reason(rec("EMPTY_OUTPUT"), [rec(None)]))
        self.assertIsNone(auto_continue_reason(rec("EMPTY_OUTPUT"), [rec("EMPTY_OUTPUT"), rec(None)]))
        self.assertEqual(auto_continue_reason(rec("EMPTY_OUTPUT"), [rec(None), rec("WORKER_ERROR")]), "infra")

    def test_quality_failure_never_continues(self):
        self.assertIsNone(auto_continue_reason(rec("CHECKS_FAILED"), [rec("CHECKS_FAILED")]))
        self.assertIsNone(auto_continue_reason({"result_summary": {}}, []))
        self.assertIsNone(auto_continue_reason({}, []))
        self.assertTrue(INFRA_ERRORS.isdisjoint(QUOTA_ERRORS))


if __name__ == "__main__":
    unittest.main()
