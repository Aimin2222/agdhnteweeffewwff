"""fix172: anchorless-shot game audio recovery.

Bounded extrapolation recovers slightly out-of-range
anchors; far/slope-insane cases stay missing (muted,
never out-of-sync).  Anchor success rate is reported.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import replay_film as rf


class TestAnchorRecovery(unittest.TestCase):
    def test_interpolation_unchanged(self):
        samples = [(100.0, 10.0), (103.0, 11.0),
                   (106.0, 12.0)]
        wall, ext = rf._wall_at_game_time_recover(
            samples, 10.5)
        self.assertAlmostEqual(wall, 101.5)
        self.assertEqual(ext, 0.0)

    def test_start_before_first_sample_recovered(self):
        # filming ~3x slower than realtime (montage_40)
        samples = [(100.0, 10.4), (101.5, 10.9),
                   (103.0, 11.4)]
        wall, ext = rf._wall_at_game_time_recover(
            samples, 10.0)
        self.assertAlmostEqual(ext, 0.4)
        self.assertAlmostEqual(wall, 100.0 - 0.4 * 3.0)

    def test_end_after_last_sample_recovered(self):
        samples = [(100.0, 10.0), (103.0, 11.0)]
        wall, ext = rf._wall_at_game_time_recover(
            samples, 11.5)
        self.assertAlmostEqual(ext, 0.5)
        self.assertAlmostEqual(wall, 104.5)

    def test_too_far_stays_missing(self):
        samples = [(100.0, 10.0), (103.0, 11.0)]
        wall, ext = rf._wall_at_game_time_recover(
            samples, 7.0)
        self.assertIsNone(wall)
        self.assertIsNone(ext)

    def test_insane_slope_stays_missing(self):
        # paused replay: game time barely advances
        samples = [(100.0, 10.0), (160.0, 10.1)]
        wall, _ = rf._wall_at_game_time_recover(
            samples, 9.5)
        self.assertIsNone(wall)

    def test_single_sample_stays_missing(self):
        wall, _ = rf._wall_at_game_time_recover(
            [(100.0, 10.0)], 9.5)
        self.assertIsNone(wall)

    def test_wiring_present(self):
        root = Path(__file__).resolve().parents[1]
        oc = (root / "montage_studio" / "one_click.py"
              ).read_text(encoding="utf-8")
        self.assertIn("[GAME_AUDIO_ANCHOR]", oc)
        self.assertIn('"game_audio",', oc)
        rfs = (root / "montage_studio" / "replay_film.py"
               ).read_text(encoding="utf-8")
        self.assertIn("anchor_extrapolated_start_s", rfs)


if __name__ == "__main__":
    unittest.main()
