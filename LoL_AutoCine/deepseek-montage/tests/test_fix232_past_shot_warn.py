"""fix232: montage_58 past-shot warn leak + parse re-ask.

58 attempt1 (345.06s) died at shot-002: attempt0
hard_reask was the effect_enhance trio, attempt1 was
capture_passes/push_in_*/transition_mask:None (all
labelled shot-001), attempt2 JSON parse error stopped
the run.  Root causes fixed here:
- single-candidate validation labels its only row
  shot-001 whatever shot is being asked (mislabel);
- classify_validation_problems was called without
  current_shot, so the fix224 past-shot warn rule
  never fired;
- executable presentation fields were hard re-asks;
- the shortened parse-failure re-ask sent the first
  2500 chars, which contain no output schema.
"""
import unittest
from montage_studio import ai_director as ad

M58_ATTEMPT0 = [
    "shot-001:effect_enhance_strength",
    "shot-001:effect_enhance_window_before",
    "shot-001:effect_enhance_window_after"]
M58_ATTEMPT1 = [
    "shot-001:capture_passes",
    "shot-001:push_in_rate_pct_per_s",
    "shot-001:push_in_duration_s",
    "shot-001:push_in_curve:None",
    "shot-001:transition_mask:None"]


class Montage58Examples(unittest.TestCase):
    def test_attempt0_past_label_warn_at_shot002(self):
        hard, warn = ad.classify_validation_problems(
            M58_ATTEMPT0, current_shot=2)
        self.assertEqual(hard, [])
        self.assertEqual(warn, M58_ATTEMPT0)

    def test_attempt1_past_label_warn_at_shot002(self):
        hard, warn = ad.classify_validation_problems(
            M58_ATTEMPT1, current_shot=2)
        self.assertEqual(hard, [])
        self.assertEqual(warn, M58_ATTEMPT1)

    def test_attempt0_relabeled_current_still_warn(self):
        # The fields were really shot-002's own; even
        # truthfully labelled they are executable
        # presentation fields, not a hard re-ask.
        probs = ad.relabel_shot_problems(M58_ATTEMPT0, 2)
        self.assertTrue(all(
            p.startswith("shot-002:") for p in probs))
        hard, warn = ad.classify_validation_problems(
            probs, current_shot=2)
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), 3)

    def test_attempt1_relabeled_only_push_in_hard(self):
        probs = ad.relabel_shot_problems(M58_ATTEMPT1, 2)
        hard, warn = ad.classify_validation_problems(
            probs, current_shot=2)
        self.assertEqual(hard, [
            "shot-002:push_in_rate_pct_per_s",
            "shot-002:push_in_duration_s",
            "shot-002:push_in_curve:None"])
        self.assertEqual(warn, [
            "shot-002:capture_passes",
            "shot-002:transition_mask:None"])


class PastShotRule(unittest.TestCase):
    def test_past_execution_field_warn(self):
        hard, warn = ad.classify_validation_problems(
            ["shot-001:camera_preset",
             "shot-001:target_focus",
             "shot-003:techniques"],
            current_shot=2)
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), 3)

    def test_current_execution_field_hard(self):
        hard, warn = ad.classify_validation_problems(
            ["shot-002:camera_preset",
             "shot-002:target_focus",
             "shot-002:push_in_rate_pct_per_s",
             "shots[0]が無い"],
            current_shot=2)
        self.assertEqual(len(hard), 4)
        self.assertEqual(warn, [])

    def test_assembled_no_current_consistent(self):
        # Assembled/cache classification (no current
        # shot) must not re-harden warn-accepted fields.
        hard, warn = ad.classify_validation_problems(
            M58_ATTEMPT0 + ["shot-002:capture_passes",
                            "shot-002:transition_mask:None",
                            "shot-002:camera_preset"])
        self.assertEqual(hard, ["shot-002:camera_preset"])
        self.assertEqual(len(warn), 5)

    def test_relabel_keeps_field_and_unlabelled(self):
        self.assertEqual(
            ad.relabel_shot_problems(
                ["shot-001:camera_preset", "shots"], 7),
            ["shot-007:camera_preset", "shots"])


class ShortenedReask(unittest.TestCase):
    def test_schema_carried_not_head(self):
        gp = {"kill_order": [0, 1],
              "edit_plan": [{}, {}], "mood": "x",
              "neg_profile": [],
              "dominant_color_plan": ["cyan", "red"]}
        kills = [{"time": 10, "skillshot": True,
                  "killer": "A", "victim": "B"},
                 {"time": 20, "killer": "A",
                  "victim": "C"}]
        prompt = ad.build_shot_prompt(gp, kills, 1, [])
        short = ad.shortened_reask_prompt(
            prompt, M58_ATTEMPT0, attempt=3)
        self.assertLess(len(short), len(prompt))
        for field in ("camera_preset",
                      "effect_enhance_strength",
                      "capture_passes", "transition_mask",
                      "push_in_rate_pct_per_s"):
            self.assertIn(field, short)
        self.assertIn("effect_enhance_strength", short)
        self.assertIn("attempt=3", short)
        # the old fix224 head slice had no schema
        self.assertNotIn('"camera_preset":',
                         prompt[:2500])


class ApplyExecutable(unittest.TestCase):
    def test_invalid_capture_passes_not_copied(self):
        plan = {"shots": [{"shot_id": "shot-001"}]}
        row = {"shot_id": "shot-001",
               "capture_passes": [
                   {"preset": "orbit_left",
                    "distance_band": "bogus",
                    "pitch_band": "mid"},
                   {"preset": "orbit_right",
                    "distance_band": "close",
                    "pitch_band": "low"}]}
        ad._validate_and_apply(plan, {"shots": [row]})
        shot = plan["shots"][0]
        self.assertNotIn("ai_capture_passes", shot)
        self.assertTrue(
            shot["ai_capture_passes_dropped_invalid"])

    def test_valid_capture_passes_copied(self):
        plan = {"shots": [{"shot_id": "shot-001"}]}
        row = {"shot_id": "shot-001",
               "capture_passes": [
                   {"preset": "orbit_left",
                    "distance_band": "mid",
                    "pitch_band": "mid"}]}
        ad._validate_and_apply(plan, {"shots": [row]})
        self.assertEqual(
            len(plan["shots"][0]["ai_capture_passes"]), 1)


if __name__ == "__main__":
    unittest.main()
