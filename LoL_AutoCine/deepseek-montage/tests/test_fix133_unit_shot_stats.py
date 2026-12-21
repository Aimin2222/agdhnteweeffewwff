"""fix133: unit-shot statistics technique book (2026-12-21).

1,706 unit shots (janetto 606 / lolnam 1,064 / shorts 36)
measured: janetto shot median 20.2s (p25-75 12.2-29.7),
peak position median 0.75, dominant colour red44/blue33/
green22.  Plan-layer guidance + soft scoring + metrics;
never a hard stop (completion-first)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad


def _kills(n):
    return [{"time": 10.0 * i, "killer": "k", "victim": "v"}
            for i in range(n)]


def _plan(n=9, dur=10.0, pre=7.5, colours=None):
    groups = [{"kill_positions": [0, 1], "emphasis_positions": [1]},
              {"kill_positions": [2, 3], "emphasis_positions": [3]},
              {"kill_positions": [4, 5], "emphasis_positions": [5]},
              {"kill_positions": [6, 7, 8],
               "emphasis_positions": [8]}][:max(1, n // 2)]
    flat = [x for g in groups for x in g["kill_positions"]]
    return {
        "kill_order": flat,
        "kill_order_reasons": [
            {"kill_index": i, "role": r, "reason": "x"}
            for i, r in enumerate(
                ["intro", "build", "build", "drop", "climax",
                 "climax", "climax", "outro", "outro"][:len(flat)])],
        "edit_plan": [{"shot_duration_seconds": dur,
                       "pre_kill_seconds": pre}
                      for _ in flat],
        "shot_groups": groups,
        "dominant_color_plan": colours or (
            ["red", "orange", "cyan", "red", "gold",
             "violet", "red", "orange", "white"][:len(flat)]),
        "finale_style": "lingering",
    }


class PromptTests(unittest.TestCase):
    def test_global_prompt_has_unit_shot_guidance(self):
        p = ad.build_global_prompt(
            {"duration": 90, "bpm": 200}, _kills(9), {})
        for tid in ad.PLAN_TECHNIQUES:
            self.assertIn(tid, p)
        self.assertIn("中央値20秒", p)
        self.assertIn("12-30秒", p)
        self.assertIn("約75%位置", p)
        self.assertIn("赤44/青33/緑22", p)
        self.assertIn("opening18/normal30/skillshot30/finale22", p)
        self.assertNotIn("13-40秒", p)

    def test_tier1_updated(self):
        self.assertIn("9-13キルなら4-6shot", ad.JANETTO_TIER1)
        self.assertIn("teal/cyan固定にせず", ad.JANETTO_TIER1)
        self.assertNotIn("13-40", ad.JANETTO_TIER1)
        self.assertIn("12-30秒", ad.TECHNIQUE_DESCRIPTIONS["tr_cut"])

    def test_cache_policy_bumped(self):
        self.assertEqual(ad.DIVERSITY_SELECTION_POLICY,
                         "fix133-unit-shot-stats-v1")


class MetricsTests(unittest.TestCase):
    def test_metrics_values(self):
        m = ad.composition_metrics(_plan())
        self.assertEqual(m["shot_count"], 4)
        self.assertEqual(m["shot_length_median_s"], 20.0)
        self.assertEqual(m["shot_length_min_s"], 20.0)
        self.assertEqual(m["shot_length_p25_s"], 20.0)
        self.assertEqual(m["kills_per_shot"], 2.25)
        # peak = emphasis kill: (10 + 7.5) / 20 = 0.875 first
        # groups; last group (20 + 7.5) / 30 = 0.917
        self.assertAlmostEqual(
            m["kill_time_in_shot_median"], 0.875, places=3)
        self.assertEqual(
            m["dominant_colour_ratios"]["warm_red"], 0.667)
        self.assertEqual(
            m["dominant_colour_ratios"]["green_teal"], 0.0)
        self.assertIsNotNone(m["category_ratios"])
        self.assertIn("peak_position_assumption", m)

    def test_peak_at_75_percent(self):
        plan = _plan(dur=10.0, pre=5.0)
        m = ad.composition_metrics(plan)
        self.assertAlmostEqual(
            m["kill_time_in_shot_ratios"][0], 0.75, places=3)

    def test_soft_problems_and_score(self):
        good = _plan(dur=10.0, pre=5.0)
        self.assertEqual(ad.unit_shot_soft_problems(good), [])
        bad = _plan(dur=2.0, pre=0.5,
                    colours=["teal"] * 9)
        probs = ad.unit_shot_soft_problems(bad)
        names = {x.split(":")[0] for x in probs}
        self.assertIn("plan_shot_length_target", names)
        self.assertIn("plan_min_shot_seconds", names)
        self.assertIn("plan_peak_position_75", names)
        self.assertIn("plan_color_palette_style", names)
        self.assertGreater(ad.unit_shot_soft_score(bad)["score"],
                           ad.unit_shot_soft_score(good)["score"])

    def test_soft_never_hard_gate(self):
        # composition_problems carries soft names for scoring,
        # but global missing-field gate must not reject on them
        bad = _plan(dur=2.0, pre=0.5, colours=["teal"] * 9)
        probs = ad.composition_problems(bad)
        self.assertTrue(any(x.startswith("plan_")
                            for x in probs))
        missing = ad.missing_master_fields(
            dict(bad, neg_profile=[]), 9)
        self.assertFalse(any(x.startswith("plan_")
                             for x in missing))


if __name__ == "__main__":
    unittest.main()
