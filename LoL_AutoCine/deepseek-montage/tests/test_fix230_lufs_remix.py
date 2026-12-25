"""fix230: LUFS target executed via post-mix measurement
+ remix (max 2).  Shortfall split game gain / BGM cut,
peak ceiling via <=2dB extra limiter, named warning.
No ducking, no uniform master raise."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import one_click as oc


class RemixAdjust(unittest.TestCase):
    def test_shortfall_split_game_and_bgm_cut(self):
        adj = oc._lufs_remix_adjust(
            -20.2, -16.0, -2.1, bgm_cut_available_db=5.0)
        self.assertFalse(adj["done"])
        self.assertAlmostEqual(adj["game_gain_db"], 2.1)
        self.assertAlmostEqual(adj["bgm_cut_delta_db"], -2.1)
        self.assertEqual(adj["limiter_extra_db"], 0.0)

    def test_no_bgm_cut_left_game_takes_rest_capped(self):
        adj = oc._lufs_remix_adjust(
            -24.6, -16.0, -18.0, bgm_cut_available_db=0.0)
        self.assertEqual(adj["bgm_cut_delta_db"], 0.0)
        self.assertEqual(adj["game_gain_db"], 6.0)

    def test_within_tolerance_done(self):
        adj = oc._lufs_remix_adjust(-16.3, -16.0, -2.1)
        self.assertTrue(adj["done"])
        self.assertEqual(adj["game_gain_db"], 0.0)

    def test_too_loud_reverses(self):
        adj = oc._lufs_remix_adjust(-12.0, -16.0, -2.1)
        self.assertLess(adj["game_gain_db"], 0.0)
        self.assertGreater(adj["bgm_cut_delta_db"], 0.0)

    def test_peak_ceiling_extra_limiter_capped_2db(self):
        adj = oc._lufs_remix_adjust(
            -20.2, -16.0, 1.0, bgm_cut_available_db=5.0)
        self.assertEqual(adj["limiter_extra_db"], 2.0)
        adj = oc._lufs_remix_adjust(
            -20.2, -16.0, -0.5, bgm_cut_available_db=5.0)
        self.assertEqual(adj["limiter_extra_db"], 1.0)

    def test_unmeasurable_none(self):
        self.assertIsNone(oc._lufs_remix_adjust(None, -16.0))


class Wiring(unittest.TestCase):
    def test_mix_loop_named_warning_and_no_ducking(self):
        src = Path(oc.__file__).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn("lufs_target_unreached", src)
        self.assertIn("_loudness_measure(", src)
        self.assertIn("MONTAGE_LUFS_TARGET", src)
        mix = src[src.index("def _mix_bgm_with_game_audio"):]
        self.assertNotIn("sidechain", mix.split(
            "def ", 1)[0].replace(
                "no sidechain", ""))


if __name__ == "__main__":
    unittest.main()
