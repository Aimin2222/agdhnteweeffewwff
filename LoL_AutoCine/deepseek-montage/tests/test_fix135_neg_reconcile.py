"""fix135: montage_27 run 3 shot-001 neg failure (2026-12-21).

Global passed attempt 0; shot-001 failed 3/3 attempts on neg
conflicts only (neg_no_shake+shake, neg_no_flash+
kill_effect:bloom_burst, neg_no_extra_fx+fx_*).  The shot
prompt listed every banned id, templated shake=0.8, and the
generic correction suggested bloom_burst.  fix135 filters
the catalog/template by the AI's declared profile and, after
retries, enforces that declaration on the least-conflicting
candidate (completion-first, cf. fix134 neg_no_xfade).
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad

PROFILE = list(ad.NEG_TECHNIQUES)
# shot-001 attempt 2 from the real log
ROW = {
    "techniques": ["cam_follow_lag", "fx_depth_blur",
                   "fx_skill_color_wash", "col_cool_blue"],
    "shake": 0.8, "kill_effect": "bloom_burst",
    "ai_text": "x",
    "camera_kill_moment": {
        "primary_technique": "shake_sway",
        "secondary_technique": None,
        "intensity": "weak", "timing": "at"},
}


class NegReconcileTest(unittest.TestCase):
    def test_real_row_conflicts_then_clean(self):
        self.assertTrue(ad.neg_conflicts(ROW, PROFILE))
        fixed, actions = ad.reconcile_neg_conflicts(ROW, PROFILE)
        self.assertEqual(ad.neg_conflicts(fixed, PROFILE), [])
        self.assertEqual(fixed["techniques"],
                         ["cam_follow_lag", "col_cool_blue"])
        self.assertEqual(fixed["shake"], 0)
        self.assertEqual(fixed["kill_effect"], "none")
        self.assertEqual(
            fixed["camera_kill_moment"]["primary_technique"],
            "cam_hold_still")
        self.assertTrue(actions)
        # original untouched
        self.assertEqual(ROW["shake"], 0.8)

    def test_no_declaration_no_change(self):
        fixed, actions = ad.reconcile_neg_conflicts(ROW, [])
        self.assertEqual(actions, [])
        self.assertEqual(fixed["techniques"], ROW["techniques"])

    def test_flash_only_keeps_nonflash_effect(self):
        row = dict(ROW, kill_effect="zoom_punch",
                   techniques=["cam_follow_lag"], shake=0,
                   ai_text="")
        fixed, _ = ad.reconcile_neg_conflicts(
            row, ["neg_no_flash"])
        self.assertEqual(fixed["kill_effect"], "zoom_punch")

    def test_banned_set_covers_fx_and_shake(self):
        banned = ad.neg_banned_techniques(PROFILE)
        self.assertIn("fx_depth_blur", banned)
        self.assertIn("shake_sway", banned)
        self.assertNotIn("cam_follow_lag", banned)
        self.assertNotIn("col_cool_blue", banned)

    def test_shot_prompt_filtered_by_profile(self):
        gp = {"kill_order": [0, 3, 4, 5, 7, 1, 2, 8, 6],
              "mood": "x", "neg_profile": PROFILE,
              "edit_plan": [{"group_kill_positions": [0],
                             "dominant_color": "red"}] * 9,
              "finale_style": "pull_back_fade",
              "music_start": 22.5, "music_duration": 67.5}
        kills = [{"time": 100 + i * 10, "skillshot": False,
                  "multi_kill_count": 1} for i in range(9)]
        prompt = ad.build_shot_prompt(
            gp, kills, 0, [],
            analysis={"duration": 90, "bpm": 200})
        self.assertNotIn("fx_depth_blur(", prompt)
        self.assertNotIn("shake_sway(", prompt)
        self.assertIn('"shake": 0', prompt)
        self.assertIn('"kill_effect": "none"', prompt)

    def test_cache_policy_bumped(self):
        self.assertEqual(ad.DIVERSITY_SELECTION_POLICY,
                         "fix135-neg-reconcile-v1")


if __name__ == "__main__":
    unittest.main()
