"""fix170: janetto spec v3.1 full material integration.

Material only: measured values + 16 preset candidates in
director prompts.  Never forced presets/camera.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad

PRESETS = [
    "janetto_wide_track", "janetto_wide_only",
    "janetto_push_in", "janetto_mid_peak",
    "janetto_opening_hook", "janetto_hero_pullback",
    "janetto_ult_punch", "janetto_blur_punch",
    "janetto_multikill_punch",
    "janetto_finale_close_section", "janetto_medium_fixed",
    "janetto_hero_linger", "janetto_recall_linger",
    "janetto_fade_out", "janetto_dof_follow",
    "janetto_color_warm_fog",
]


class TestJanettoSpecMaterial(unittest.TestCase):
    def test_all_16_presets_present(self):
        for name in PRESETS:
            self.assertIn(name, ad.JANETTO_SPEC_V31_TEXT)

    def test_measured_values_present(self):
        text = ad.JANETTO_SPEC_V31_TEXT
        for needle in ("占有4-8%", "10-22%", "2.1°/s",
                       "+20-35%/s", "56°", "20°級", "FOV40",
                       "33-53%", "HPバーのみ", "1戦闘1カット"):
            self.assertIn(needle, text)

    def test_material_not_forced_and_compact(self):
        text = ad.JANETTO_SPEC_V31_TEXT
        self.assertIn("強制なし", text)
        self.assertIn("無視してよい", text)
        self.assertIn("あなたが判断", text)
        # compact vs the 11,383-byte spec file
        self.assertLess(len(text), 2000)

    def test_injected_into_both_prompts(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "montage_studio" / "ai_director.py"
               ).read_text(encoding="utf-8")
        # definition + global prompt + per-shot prompt
        self.assertGreaterEqual(
            src.count("JANETTO_SPEC_V31_TEXT"), 3)


if __name__ == "__main__":
    unittest.main()
