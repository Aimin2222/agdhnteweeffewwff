"""fix224: no presentation pass/fail; warn-accept (b)/(c)."""
import unittest
from montage_studio import ai_director as ad


class ClassifyTests(unittest.TestCase):
    def test_attempt10_problems_are_warn(self):
        hard, warn = ad.classify_validation_problems([
            "shot-001:zoom_endpoint_offset_s:-0.56 "
            "inconsistent with kill [-0.15,0.15]",
            "shot-010:camera_preset_concentration:"
            "orbit_leftx9>7"], current_shot=10)
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), 2)

    def test_past_shot_always_warn(self):
        hard, warn = ad.classify_validation_problems(
            ["shot-001:camera_preset"], current_shot=10)
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), 1)

    def test_neg_tier_lut_warn(self):
        hard, warn = ad.classify_validation_problems([
            "shot-003:neg_conflict:neg_no_flash+"
            "flash_brightness",
            "shot-003:tier", "shot-003:lut",
            "shot-003:camera_kill_moment.secondary_technique"])
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), 4)

    def test_execution_impossible_stays_hard(self):
        hard, warn = ad.classify_validation_problems([
            "shot-002:camera_preset",
            "shot-002:target_focus",
            "shot-002:push_in_rate_pct_per_s",
            "shots[0]が無い"])
        self.assertEqual(len(hard), 4)
        self.assertEqual(warn, [])


class JsonRepairTests(unittest.TestCase):
    def test_missing_comma_repaired(self):
        obj = ad._loads_ai_json(
            '{"shots":[{"camera_preset":"orbit_left" '
            '"tier":"hot"}]}')
        self.assertEqual(
            obj["shots"][0]["camera_preset"], "orbit_left")

    def test_truncated_repaired(self):
        obj = ad._loads_ai_json(
            '{"shots":[{"camera_preset":"orbit_left",'
            '"reason":"abc')
        self.assertEqual(
            obj["shots"][0]["camera_preset"], "orbit_left")

    def test_incomplete_trailing_key_dropped(self):
        obj = ad._loads_ai_json(
            '{"shots":[{"camera_preset":"orbit_left",'
            '"tier"')
        self.assertEqual(
            obj["shots"][0]["camera_preset"], "orbit_left")


class PromptTests(unittest.TestCase):
    def test_preset_counts_shown(self):
        prev = [{"camera_preset": "orbit_left"}] * 3
        note = ad.diversity_allocation_note(prev, 3, 14)
        self.assertIn("orbit_leftx3", note)


if __name__ == "__main__":
    unittest.main()
