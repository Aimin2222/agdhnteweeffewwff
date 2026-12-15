"""fix83: UI colors back to pre-fix80 defaults; AI features kept."""
import pathlib
import unittest

import montage_studio.desktop as desktop
from montage_studio.desktop import (
    ai_badge_state, file_slot_filled, phase_label_for_message,
    shot_plan_rows)


class Fix83UiColorsTest(unittest.TestCase):
    def test_dark_theme_removed(self):
        self.assertFalse(hasattr(desktop, "THEME"))
        self.assertFalse(hasattr(desktop, "apply_dark_theme"))
        src = pathlib.Path(desktop.__file__).read_text(
            encoding="utf-8")
        for token in ("#0a0e1a", "#c8aa6e", "Accent.TButton",
                      "Muted.TLabel", "Header.TLabel"):
            self.assertNotIn(token, src)

    def test_ai_features_kept(self):
        self.assertEqual(ai_badge_state("qwen3:4b", True)[1],
                         "ready")
        self.assertTrue(file_slot_filled(r"E:\music\song.mp3"))
        self.assertEqual(
            phase_label_for_message("ローカルAI演出判断：使用"),
            "AI演出判断中")
        self.assertEqual(shot_plan_rows(None), [])


if __name__ == "__main__":
    unittest.main()
