"""fix136: systemic completion-first shot reconcile.

montage_27 failed four runs in a row on different
structural/contradiction gates while AI presentation was
present.  After correction retries, the least-problem
candidate is reconciled (equivalent forms translated, the
AI's own neg declaration enforced, subordinate fields
derived from its other choices) and re-validated clean.
Hard stop remains only with no usable presentation.
"""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad

PROFILE = list(ad.NEG_TECHNIQUES)


def valid_row():
    return {
        "camera_preset": "wide_establish",
        "camera_style": "orbit",
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "capture_passes": [{"preset": "wide_establish",
                            "distance_band": "far",
                            "pitch_band": "mid"}],
        "target_focus": {"killer": 0.7, "victim": 0.3},
        "target_focus_fallback": "killer_only",
        "techniques": ["wide_establish", "col_cool_blue"],
        "tier": "medium", "lut": "sun",
        "camera_track_target": "protagonist",
        "transition_in": "cut", "skillshot_color": "cyan",
        "skillshot_timing": "kill", "kill_effect": "none",
        "beat_effect": "none", "camera_mode": "preset",
        "motion_blur": "none", "distance_band": "far",
        "pitch_band": "mid", "height_transition": "none",
        "camera_distance_mult": 1.24,
        "camera_yaw_offset_deg": 0.0, "camera_pitch_deg": 42.0,
        "punch_strength": 0.5, "speed_ramp_slow": 0.85,
        "speed_ramp_fast": 1.05, "skillshot_emphasis": 0.5,
        "saturation": 1.0, "contrast": 1.0,
        "bloom_opacity": 0.0, "shake": 0.0,
        "flash_brightness": 0.0, "cinema_bar_fraction": 0.0,
        "subject_occupancy_target_pct": 10.0,
        "camera_kill_moment": {
            "primary_technique": "cam_hold_still",
            "secondary_technique": None,
            "intensity": "weak", "timing": "at"},
    }


def problems(row):
    return ad.missing_required_ai_fields(
        {"shots": [copy.deepcopy(row)]}, 1,
        allow_derived_camera_kill_moment=True,
        neg_profile=PROFILE)


class ShotReconcileTest(unittest.TestCase):
    def assert_reconciles(self, row):
        self.assertTrue(problems(row), "row should start invalid")
        fixed, actions = ad.reconcile_shot_candidate(
            row, PROFILE)
        self.assertEqual(problems(fixed), [],
                         f"actions={actions}")
        return fixed, actions

    def test_valid_row_unchanged_problems(self):
        self.assertEqual(problems(valid_row()), [])

    def test_shot005_shape_neg_plus_kill_effect_plus_secondary(self):
        # montage_27 run 4 shot-005: neg conflicts plus
        # invalid kill_effect / ckm secondary on every attempt.
        row = valid_row()
        row["techniques"] = ["wide_establish", "col_cool_blue",
                             "fx_skill_anticipation_zoom",
                             "fx_skill_color_wash"]
        row["kill_effect"] = "sparkle_burst"
        row["camera_kill_moment"]["secondary_technique"] = \
            "cam_hold_still"  # == primary class conflict path
        row["camera_kill_moment"]["primary_technique"] = \
            "cam_hold_still"
        fixed, _ = self.assert_reconciles(row)
        self.assertNotIn("fx_skill_color_wash",
                         fixed["techniques"])
        self.assertEqual(fixed["kill_effect"], "none")

    def test_techniques_unknown_too_many_conflict(self):
        row = valid_row()
        row["techniques"] = ["wide_establish", "bogus_id",
                             "col_noir", "col_teal_orange",
                             "orbit", "push_in", "pull_back",
                             "high_crane"]
        fixed, _ = self.assert_reconciles(row)
        self.assertLessEqual(len(fixed["techniques"]), 6)
        self.assertNotIn("bogus_id", fixed["techniques"])

    def test_enum_synonyms_and_numeric_strings(self):
        row = valid_row()
        row.update({"tier": "high", "lut": "teal",
                    "transition_in": "hard_cut",
                    "skillshot_timing": "before",
                    "camera_distance_mult": "1.24",
                    "shake": "0"})
        fixed, _ = self.assert_reconciles(row)
        self.assertEqual(fixed["tier"], "hot")
        self.assertEqual(fixed["transition_in"], "cut")

    def test_missing_subordinate_fields(self):
        row = valid_row()
        for f in ("saturation", "contrast", "bloom_opacity",
                  "viewpoint_sequence", "capture_passes",
                  "target_focus", "target_focus_fallback"):
            row.pop(f)
        self.assert_reconciles(row)

    def test_ckm_invalid_subfields(self):
        row = valid_row()
        row["camera_kill_moment"] = {
            "primary_technique": "spin_fast",
            "secondary_technique": "spin_fast",
            "intensity": "huge", "timing": "whenever"}
        fixed, _ = self.assert_reconciles(row)
        self.assertIn(
            fixed["camera_kill_moment"]["primary_technique"],
            ad.KILL_CAMERA_TECHNIQUES)

    def test_no_presentation_not_reconciled(self):
        self.assertFalse(ad._shot_has_presentation({}))
        self.assertFalse(ad._shot_has_presentation(
            {"tier": "hot"}))
        self.assertTrue(ad._shot_has_presentation(valid_row()))

    def test_policy_bumped(self):
        self.assertEqual(ad.DIVERSITY_SELECTION_POLICY,
                         "fix136-shot-reconcile-v1")


if __name__ == "__main__":
    unittest.main()


class PromptBudgetTest(unittest.TestCase):
    def test_budgets_and_estimate(self):
        self.assertEqual(ad.PROMPT_BUDGET_TOKENS,
                         {"global": 4000, "shot": 5000})
        self.assertGreater(ad.estimate_tokens("あ" * 100), 90)
        note = ad.prompt_budget_note("shot-001", "x" * 400)
        self.assertIn("[PROMPT_BUDGET]", note)
        self.assertIn("num_ctx=16384", note)
