"""fix80 UI helpers: theme/badge/phase/shot-plan rows (headless)."""
import unittest

from montage_studio.desktop import (
    THEME, ai_badge_state, file_slot_filled,
    phase_label_for_message, shot_plan_rows)


class Fix80UiTest(unittest.TestCase):
    def test_theme_is_dark_lol(self):
        self.assertEqual(THEME["bg"], "#0a0e1a")
        self.assertEqual(THEME["gold"], "#c8aa6e")

    def test_ai_badge_states(self):
        self.assertEqual(ai_badge_state("", False)[1], "disabled")
        self.assertEqual(
            ai_badge_state("qwen3:4b", None)[1], "checking")
        text, state = ai_badge_state("qwen3:4b", True)
        self.assertEqual(state, "ready")
        self.assertIn("qwen3:4b", text)
        self.assertEqual(
            ai_badge_state("qwen3:4b", False)[1], "not_ready")

    def test_file_slot(self):
        self.assertFalse(file_slot_filled(""))
        self.assertFalse(file_slot_filled("  "))
        self.assertTrue(file_slot_filled(r"E:\music\song.mp3"))

    def test_phase_labels(self):
        self.assertEqual(
            phase_label_for_message("ローカルAI演出判断：使用"),
            "AI演出判断中")
        self.assertEqual(
            phase_label_for_message("撮影中 shot-001"), "3D撮影中")
        self.assertEqual(phase_label_for_message("???"), "")

    def test_shot_plan_rows_ai_and_rule(self):
        plan = {
            "shots": [
                {"shot_id": "shot-001", "output_start": 0,
                 "anchor_output": 180,
                 "events": [{"role": "kill"}]},
                {"shot_id": "shot-002", "output_start": 360,
                 "anchor_output": 600,
                 "events": [{"role": "kill"},
                            {"role": "kill"}]},
            ],
            "auto_judgment": {"shots": [
                {"shot_id": "shot-001", "tier": "quiet"},
                {"shot_id": "shot-002", "tier": "hot",
                 "is_final": True,
                 "ai_choice": {"tier": "hot", "lut": "sun",
                               "punch": 0.10}},
            ]},
        }
        rows = shot_plan_rows(plan)
        self.assertEqual(rows[0][4:], ("quiet", "(rule)", "-",
                                       "ルール"))
        self.assertEqual(rows[1][2], "最終")
        self.assertEqual(rows[1][3], "2")
        self.assertEqual(rows[1][4:], ("hot", "sun", "0.10",
                                       "AI"))

    def test_shot_plan_rows_empty(self):
        self.assertEqual(shot_plan_rows(None), [])
        self.assertEqual(shot_plan_rows({}), [])


if __name__ == "__main__":
    unittest.main()
