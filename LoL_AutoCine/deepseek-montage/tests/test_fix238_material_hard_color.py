"""fix238: montage_59 evaluation follow-up (all five).

1 close-up material, 2 occlusion direction material,
3 fixed colour base range, 4 hard = execution only,
5 technique-bias material.  Material only, no gates.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc
import unittest


class Fix238(unittest.TestCase):
    def test_material_counts_wide_run(self):
        prev = [
            {"subject_occupancy_target_pct": 6,
             "camera_pitch_deg": 58,
             "camera_preset": "orbit_left"},
            {"subject_occupancy_target_pct": 8,
             "camera_pitch_deg": 55,
             "camera_preset": "orbit_left"},
            {"subject_occupancy_target_pct": 20,
             "camera_pitch_deg": 30,
             "camera_preset": "push_in"},
            {"subject_occupancy_target_pct": 7,
             "camera_pitch_deg": 52,
             "camera_preset": "orbit_left"},
        ]
        text = ad.fix238_material(prev, 4, 11)
        self.assertIn("寄り(15%以上)1", text)
        self.assertIn("ワイド(10%未満)3", text)
        self.assertIn("直前ワイド連続1", text)
        self.assertIn("orbit_leftx3", text)
        self.assertIn("強制・合否なし", text)
        self.assertIn("占有 ワイド4-8", text)

    def test_occlusion_directions_named(self):
        kill = {"position": {"x": 14000, "y": 14000},
                "multi_kill_count": 1}
        text = ad.camera_direction_material(kill, 5, 11)
        self.assertIn("前景遮蔽リスク高方向", text)
        self.assertIn("低方向", text)
        self.assertIn("方向選択はAI", text)

    def test_hard_only_execution_fields(self):
        probs = [
            "shot-003:camera_preset:unknown_x",
            "shot-003:target_focus",
            "shot-003:some_new_numeric_field:99",
            "shot-003:unknown_vocab:zzz",
            "shot-003:push_in_curve",
        ]
        hard, warn = ad.classify_validation_problems(
            probs, current_shot=3)
        self.assertEqual(
            [p.split(":")[1] for p in hard],
            ["camera_preset", "target_focus", "push_in_curve"])
        self.assertEqual(len(warn), 2)

    def test_past_shot_still_warn(self):
        hard, warn = ad.classify_validation_problems(
            ["shot-001:camera_preset:x"], current_shot=5)
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), 1)

    def test_base_grade_clamped_both_paths(self):
        plan = {"ai_master": {"base_grade": {
            "lut": "haze", "saturation": 2.0,
            "contrast": 0.5}}}
        cfg, applied = oc._apply_base_grade_cfg({}, plan)
        self.assertTrue(applied)
        self.assertEqual(cfg["ai_base_saturation"], 1.25)
        self.assertEqual(cfg["ai_base_contrast"], 0.90)
        plan2 = {"ai_master": {"base_grade": {
            "saturation": "bad", "contrast": None}}}
        cfg2, _ = oc._apply_base_grade_cfg({}, plan2)
        self.assertNotIn("ai_base_saturation", cfg2)
        self.assertNotIn("ai_base_contrast", cfg2)


if __name__ == "__main__":
    unittest.main()
