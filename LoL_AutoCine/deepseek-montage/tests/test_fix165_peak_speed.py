"""fix165: speed coupling to the AI-chosen effect peak.

AI judges slow_into_peak or none; program executes within
existing caps (slow floor 0.50, fast cap 1.12) and preserves
total output duration (music sync).  Peak output shift is
measured and recorded, never hidden.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import effect_peak as ep


CHOICE = {"speed_mode": "slow_into_peak", "slow_speed": 0.6,
          "restore_speed": 1.12, "slow_window": 0.6,
          "restore_window": 0.6}


class TestSpeedValidation(unittest.TestCase):
    CANDS = [{"peak_id": 1, "time": 2.0}]

    def _obj(self, **kw):
        obj = {"peak_id": 1, "emphasis": "color_bloom",
               "strength": 0.8, "window_before": 0.15,
               "window_after": 0.35, "dim_before": True,
               "reason": "test"}
        obj.update(CHOICE)
        obj.update(kw)
        return obj

    def test_valid_speed_choice(self):
        choice, problems = ep.validate_ai_choice(
            self._obj(), self.CANDS)
        self.assertEqual(problems, [])
        self.assertEqual(choice["speed_mode"],
                         "slow_into_peak")

    def test_none_speed_valid(self):
        choice, problems = ep.validate_ai_choice(
            self._obj(speed_mode="none"), self.CANDS)
        self.assertEqual(problems, [])
        self.assertEqual(choice["speed_mode"], "none")

    def test_speed_caps_named(self):
        choice, problems = ep.validate_ai_choice(
            self._obj(slow_speed=0.3, restore_speed=1.5),
            self.CANDS)
        self.assertIsNone(choice)
        self.assertTrue(any("slow_speed" in p
                            for p in problems))
        self.assertTrue(any("restore_speed" in p
                            for p in problems))

    def test_speed_without_peak_rejected(self):
        choice, problems = ep.validate_ai_choice(
            self._obj(peak_id=None, emphasis="none"),
            self.CANDS)
        self.assertIsNone(choice)
        self.assertTrue(any("speed_mode" in p
                            for p in problems))


class TestBuildSpeedSegments(unittest.TestCase):
    def test_duration_preserved_and_caps(self):
        existing = [{"start": 0.0, "end": 6.0, "speed": 1.0}]
        segs, info = ep.build_speed_segments(
            existing, 6.0, 3.0, CHOICE)
        self.assertIsNotNone(segs)
        # total output duration preserved (music sync)
        self.assertAlmostEqual(info["duration_delta_s"], 0.0,
                               delta=0.05)
        for seg in segs:
            self.assertGreaterEqual(seg["speed"], 0.50)
            self.assertLessEqual(seg["speed"], 1.12)
        slow = [s for s in segs
                if s["start"] >= 2.4 and s["end"] <= 3.0]
        self.assertTrue(slow)
        self.assertTrue(all(s["speed"] == 0.6 for s in slow))
        restore = [s for s in segs
                   if s["start"] >= 3.0 and s["end"] <= 3.6]
        self.assertTrue(all(s["speed"] == 1.12
                            for s in restore))
        # peak shift measured (slow delays it, lead-in
        # compensation pulls it back; either way recorded)
        self.assertIn("peak_output_shift_s", info)

    def test_none_returns_no_change(self):
        segs, info = ep.build_speed_segments(
            [{"start": 0.0, "end": 6.0, "speed": 1.0}],
            6.0, 3.0, {"speed_mode": "none"})
        self.assertIsNone(segs)
        self.assertEqual(info["mode"], "none")

    def test_existing_ramp_respected_outside_windows(self):
        existing = [{"start": 0.0, "end": 2.0, "speed": 1.06},
                    {"start": 2.0, "end": 4.0, "speed": 0.8},
                    {"start": 4.0, "end": 6.0, "speed": 1.0}]
        segs, info = ep.build_speed_segments(
            existing, 6.0, 3.0, CHOICE)
        head = [s for s in segs if s["end"] <= 1.8]
        self.assertTrue(head)
        # compensation may only raise outside-window speeds
        # toward the 1.12 cap, never lower the director ramp
        self.assertTrue(all(1.06 <= s["speed"] <= 1.12
                            for s in head))


if __name__ == "__main__":
    unittest.main()
