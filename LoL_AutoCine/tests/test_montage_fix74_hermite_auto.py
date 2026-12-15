"""fix74: internal Hermite + quasi-dense linear keys, and
file+music-only one-click automation defaults."""
import unittest

from montage_studio.auto_director import (
    apply_file_music_only_defaults)
from montage_studio.sequence_capture import (
    build_sequence_keyframes, hermite_channel_values)


class FakePlan:
    def offset_at(self, t):
        return (0.0, 1000.0, -750.0)

    def rotation_at(self, t):
        return {"x": 0.0, "y": 50.0, "z": 0.0}

    def fov_at(self, t):
        return 55.0


class HermiteTests(unittest.TestCase):
    def test_exact_at_control_points_and_clamped(self):
        times = [0.0, 1.0, 2.0, 3.0]
        values = [0.0, 10.0, 10.0, 30.0]
        out = hermite_channel_values(
            times, values, [-1.0, 0.0, 1.0, 2.0, 3.0, 9.0])
        self.assertEqual(out, [0.0, 0.0, 10.0, 10.0, 30.0, 30.0])

    def test_c1_no_velocity_step_at_control_point(self):
        # Slope just before/after a control point must match
        # (linear interpolation would step 10 -> 0 here).
        times = [0.0, 1.0, 2.0]
        values = [0.0, 10.0, 10.0]
        eps = 1e-4
        before = hermite_channel_values(times, values, [1.0 - eps])[0]
        after = hermite_channel_values(times, values, [1.0 + eps])[0]
        slope_before = (10.0 - before) / eps
        slope_after = (after - 10.0) / eps
        self.assertAlmostEqual(slope_before, slope_after, delta=0.05)

    def test_linear_channel_stays_linear(self):
        out = hermite_channel_values(
            [0.0, 2.0, 4.0], [0.0, 20.0, 40.0], [1.0, 3.0],
            tension=0.5)
        self.assertAlmostEqual(out[0], 10.0, places=6)
        self.assertAlmostEqual(out[1], 30.0, places=6)

    def test_invalid_input_raises(self):
        with self.assertRaises(ValueError):
            hermite_channel_values([0.0, 0.0], [1.0, 2.0], [0.0])
        with self.assertRaises(ValueError):
            hermite_channel_values([0.0], [float("nan")], [0.0])

    def test_sequence_keys_still_quasi_dense_linear(self):
        samples = [(100.0, (0.0, 0.0, 0.0)),
                   (101.0, (300.0, 0.0, -200.0)),
                   (102.0, (350.0, 0.0, -220.0)),
                   (103.0, (700.0, 0.0, -400.0))]
        diag = {}
        seq = build_sequence_keyframes(
            samples, FakePlan(), 100.0, 103.0,
            kill_times=[102.0], diagnostics=diag)
        for channel in ("cameraPosition", "cameraRotation",
                        "fieldOfView"):
            self.assertTrue(all(
                k["blend"] == "linear" for k in seq[channel]))
        times = [k["time"] for k in seq["cameraPosition"]]
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertLessEqual(max(gaps), 0.26)
        self.assertEqual(diag["internal_interpolation"],
                         "hermite_fix74")
        self.assertLessEqual(
            diag["hermite_max_position_deviation"], 60.0)
        self.assertLessEqual(
            diag["hermite_max_rotation_deviation_deg"], 2.0)
        # Ends exact.
        self.assertAlmostEqual(
            seq["cameraPosition"][0]["value"]["x"], 0.0, places=4)
        self.assertAlmostEqual(
            seq["cameraPosition"][-1]["value"]["x"], 700.0,
            places=4)


class AutoDirectorTests(unittest.TestCase):
    def test_forces_automation_keeps_materials(self):
        values = {
            "recording": "a.mp4", "music": "song.mp3",
            "output_dir": "out", "output_mode": "vertical",
            "mode": "partial", "music_section_auto": False,
            "climax_align": False, "effects_preset": "手動",
            "scene_scope": "kill", "lead_in_sec": 3.0,
        }
        out = apply_file_music_only_defaults(values)
        self.assertEqual(out["mode"], "auto")
        self.assertTrue(out["music_section_auto"])
        self.assertTrue(out["climax_align"])
        self.assertEqual(out["effects_preset"], "おまかせ")
        self.assertEqual(out["scene_scope"], "auto")
        self.assertEqual(out["recording"], "a.mp4")
        self.assertEqual(out["music"], "song.mp3")
        self.assertEqual(out["output_mode"], "vertical")
        # Explicit lead-in kept; missing lead-out filled.
        self.assertEqual(out["lead_in_sec"], 3.0)
        self.assertEqual(out["lead_out_sec"], 1.5)
        # Input not mutated.
        self.assertEqual(values["mode"], "partial")


if __name__ == "__main__":
    unittest.main()
