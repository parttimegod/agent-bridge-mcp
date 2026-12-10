import tempfile
import unittest
from pathlib import Path

import costs
from costs import CostModel, overlap_share, quota_delta

TABLE = {
    "codex": {"": {"S": [0.03, 0.005], "M": [0.07, 0.012], "L": [0.15, 0.025]}},
    "claude": {
        "haiku": {"S": [0.01, 0.002]},
        "sonnet": {"M": [0.04, 0.006]},
        "opus": {"L": [0.10, 0.015]},
    },
}


class CostsTest(unittest.TestCase):
    def test_lookup_fallback_order(self):
        m = CostModel(TABLE)
        self.assertEqual(m.estimate("claude", "sonnet", "M"), (0.04, 0.006))
        self.assertEqual(m.estimate("codex", "gpt", "L"), (0.15, 0.025))  # [key][""][size]
        self.assertEqual(m.estimate("codex", "gpt", "XL"), (0.07, 0.012))  # [key][""]["M"]
        self.assertEqual(m.estimate("nope", "x", "S"), (0.05, 0.007))
        m2 = CostModel(TABLE, {"codex|gpt|L": {"5h": 0.5, "week": 0.1, "n": 2}})
        self.assertEqual(m2.estimate("codex", "gpt", "L"), (0.5, 0.1))

    def test_observe_ema_and_count(self):
        m = CostModel(TABLE)
        m.observe("codex", "", "S", 0.10, 0.02)
        e = m.learned()["codex||S"]
        self.assertAlmostEqual(e["5h"], 0.10)
        self.assertEqual(e["n"], 1)
        m.observe("codex", "", "S", 0.20, 0.04)
        e = m.learned()["codex||S"]
        self.assertAlmostEqual(e["5h"], 0.3 * 0.20 + 0.7 * 0.10)
        self.assertAlmostEqual(e["week"], 0.3 * 0.04 + 0.7 * 0.02)
        self.assertEqual(e["n"], 2)

    def test_observe_ignores_window_reset(self):
        m = CostModel(TABLE)
        d5, dw = quota_delta({"left_5h": 0.5, "left_week": 0.9},
                             {"left_5h": 0.9, "left_week": 0.85})
        self.assertIsNone(d5)
        self.assertAlmostEqual(dw, 0.05)
        self.assertEqual(quota_delta(None, {"left_5h": 1}), (None, None))
        self.assertEqual(quota_delta({"left_5h": None, "left_week": 0.5},
                                     {"left_5h": 0.4, "left_week": None}), (None, None))
        m.observe("codex", "", "S", None, None)
        self.assertEqual(m.learned(), {})
        m.observe("codex", "", "S", None, 0.01)
        self.assertEqual(m.estimate("codex", "", "S"), (0.03, 0.01))

    def test_share_scales_delta(self):
        m = CostModel(TABLE)
        m.observe("codex", "", "M", 0.10, 0.02, share=0.5)
        self.assertAlmostEqual(m.learned()["codex||M"]["5h"], 0.05)

    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / "costs.json"
            m = CostModel(TABLE)
            m.observe("claude", "sonnet", "M", 0.08, 0.01)
            m.save(p)
            self.assertEqual([x.name for x in p.parent.iterdir()], ["costs.json"])
            m2 = CostModel.load(TABLE, p)
            self.assertEqual(m2.learned(), m.learned())
            self.assertEqual(m2.estimate("claude", "sonnet", "M"), (0.08, 0.01))
            p.write_text("{bad", encoding="utf-8")
            self.assertEqual(CostModel.load(TABLE, p).learned(), {})
            self.assertEqual(CostModel.load(TABLE, Path(d) / "none.json").learned(), {})

    def test_overlap_share_falls_back_to_agent(self):
        job = {"job_id": "a", "agent": "codex", "started_at": 10, "finished_at": 20}
        others = [job,
                  {"job_id": "b", "agent": "codex", "started_at": 15, "finished_at": 30},
                  {"job_id": "c", "agent": "claude", "started_at": 12, "finished_at": 18},
                  {"job_id": "d", "agent": "codex", "started_at": 20, "finished_at": 25}]
        self.assertAlmostEqual(overlap_share(job, others), 0.5)

    def test_overlap_share(self):
        job = {"job_id": "a", "quota_key": "codex", "started_at": 100, "finished_at": 200}
        others = [
            {"job_id": "a", "quota_key": "codex", "started_at": 100, "finished_at": 200},
            {"job_id": "b", "quota_key": "codex", "started_at": 150, "finished_at": 300},
            {"job_id": "c", "quota_key": "codex", "started_at": 50, "finished_at": None},
            {"job_id": "d", "quota_key": "claude", "started_at": 150, "finished_at": 160},
            {"job_id": "e", "quota_key": "codex", "started_at": 300, "finished_at": 400},
        ]
        self.assertAlmostEqual(overlap_share(job, others), 1 / 3)
        self.assertEqual(overlap_share(job, []), 1.0)


if __name__ == "__main__":
    unittest.main()
