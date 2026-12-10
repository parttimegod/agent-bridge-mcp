import json
import tempfile
import unittest
from pathlib import Path

import capabilities as cap

MANIFEST = Path(__file__).resolve().parent.parent / "departments.json"


class CapabilitiesTests(unittest.TestCase):
    def setUp(self):
        self.doc = cap.load_manifest(MANIFEST)

    def test_manifest_validates(self):
        self.assertEqual(cap.validate_manifest(self.doc), [])
        self.assertIsInstance(self.doc["costs"], dict)

    def test_validate_reports_unknown_cap_and_bad_size(self):
        self.doc["departments"]["codex"]["modes"]["read-only"]["caps"].append("fly")
        self.doc["departments"]["claude"]["models"]["XL"] = "opus"
        errs = " | ".join(cap.validate_manifest(self.doc))
        self.assertIn("fly", errs)
        self.assertIn("XL", errs)
        self.assertNotEqual(cap.validate_manifest({}), [])

    def test_lanes_for_each_orchestrator_has_one_self_lane_last(self):
        for orch in cap.ORCHESTRATORS:
            lanes = cap.lanes_for(self.doc, orch)
            self.assertEqual(len(lanes), 8)
            self.assertEqual([l.index for l in lanes], list(range(8)))
            self.assertEqual([l.is_self for l in lanes].count(True), 1)
            self.assertTrue(lanes[-1].is_self)
            self.assertEqual(lanes[-1].mode, orch)
            self.assertEqual(lanes[-1].label, "self")
        self.assertEqual(cap.lanes_for(self.doc, "codex")[0].label, "codex/read-only")

    def test_self_lanes_never_use_opus_or_fable(self):
        for orch in cap.ORCHESTRATORS:
            lane = cap.lanes_for(self.doc, orch)[-1]
            for m in lane.models.values():
                self.assertIn(m, ("", "sonnet", "haiku"))
        self.doc["self"]["claude-code"]["models"]["L"] = "opus"
        self.assertTrue(any("opus" in e for e in cap.validate_manifest(self.doc)))

    def test_private_data_only_on_claude_and_claude_code_self(self):
        for orch in cap.ORCHESTRATORS:
            for l in cap.lanes_for(self.doc, orch):
                if "private_data" in l.caps:
                    self.assertTrue(
                        l.department == "claude"
                        or (l.is_self and orch == "claude-code"))
        self.doc["departments"]["codex"]["modes"]["read-only"]["caps"].append("private_data")
        self.assertNotEqual(cap.validate_manifest(self.doc), [])

    def test_unverified_merges_probe_results(self):
        lanes = {l.label: l for l in cap.lanes_for(self.doc, "codex")}
        self.assertEqual(lanes["self"].unverified, frozenset())
        self.assertEqual(lanes["codex/workspace-write"].unverified, frozenset())
        self.assertEqual(lanes["claude/auto"].unverified, frozenset({"web"}))
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "v.json"
            self.assertEqual(cap.load_verified(p), {})
            cap.save_verified(p, "claude", "auto", "web", True, "2026-12-07T00:00:00Z")
            cap.save_verified(p, "claude", "auto", "private_data", False, "2026-12-07T00:00:00Z")
            v = cap.load_verified(p)
            self.assertTrue(v["claude/auto/web"]["ok"])
        lanes = {l.label: l for l in cap.lanes_for(self.doc, "codex", v)}
        self.assertEqual(lanes["claude/auto"].unverified, frozenset())

    def test_policy_caps_never_unverified(self):
        for orch in cap.ORCHESTRATORS:
            for lane in cap.lanes_for(self.doc, orch):
                self.assertFalse(lane.unverified & cap.POLICY_CAPS, lane.label)

    def test_codex_read_only_read_is_unverified_until_probed(self):
        lanes = {l.label: l for l in cap.lanes_for(self.doc, "claude-code")}
        self.assertIn("read", lanes["codex/read-only"].unverified)

    def test_lane_is_hashable(self):
        lanes = cap.lanes_for(self.doc, "claude-code")
        self.assertEqual(len(set(lanes)), len(lanes))

    def test_self_model_check_catches_full_ids(self):
        doc = json.loads(json.dumps(self.doc))
        doc["self"]["claude-code"]["models"]["L"] = "claude-opus-5-5"
        self.assertTrue(any("must not use" in e for e in cap.validate_manifest(doc)))

    def test_cost_key_for_self(self):
        lanes = cap.lanes_for(self.doc, "claude-code")
        self.assertEqual(lanes[-1].cost_key, "self:claude-code")
        self.assertEqual(lanes[0].cost_key, "codex")
        self.assertEqual(lanes[-1].quota_key, "max")
        self.assertEqual(cap.lanes_for(self.doc, "codex")[-1].quota_key, "codex")


if __name__ == "__main__":
    unittest.main()
