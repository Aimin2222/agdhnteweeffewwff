"""fix118: pulse/flash flicker caps, min camera height, caches.

montage_14: [FLICKER] p95=0.0536, jump pairs ~18 frames apart
(beat 0.3s) all in shot-001 flash+effect_pulse; ground-grazing
shot-003/006; total 2473s with replay_parse 293s re-scanned
every run.  Aimin: fine keys stay, low camera stays with a
minimum-height guarantee.
"""
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import one_click as oc
from montage_studio import replay_events as re_
from montage_studio import replay_film as rf


class PulseEnvelopeTests(unittest.TestCase):
    def test_envelope_is_raised_cosine_squared(self):
        expr = oc._pulse_env_expr("t", 1.0, 0.3)
        self.assertIn("pow((cos(", expr)
        self.assertIn("+1)/2,2)", expr)
        self.assertNotIn("abs(", expr)

    def test_beat_params_caps_lowered(self):
        bp = oc._beat_params([i * 0.3 for i in range(20)], 1.0)
        self.assertTrue(bp["brightness_expr"].startswith("0.0080*"))
        self.assertTrue(bp["zoom_breath_expr"].startswith("1.0+0.0060*"))

    def test_pulse_width_wider_than_cos8(self):
        # cos^8 half-width at 0.3s was ~39ms; fix118 ~109ms
        self.assertGreater(oc._pulse_width_ms(0.3), 90)

    def test_skillshot_caps_lowered(self):
        shot = {"ai_skillshot_emphasis": 1.0,
                "ai_skillshot_timing": "kill"}
        center, sat, ca = oc._skillshot_pulse(shot, 2.0)
        self.assertEqual((center, sat, ca), (2.0, 0.18, 4))


class MinHeightTests(unittest.TestCase):
    def test_low_ray_extended_preserving_pitch(self):
        horiz, dy, raised = rf._clamp_min_height(932.0, 629.0)
        self.assertTrue(raised)
        self.assertAlmostEqual(dy, rf.MIN_CAMERA_HEIGHT)
        self.assertAlmostEqual(horiz / dy, 932.0 / 629.0, places=6)

    def test_high_camera_untouched(self):
        self.assertEqual(rf._clamp_min_height(1000.0, 900.0),
                         (1000.0, 900.0, False))

    def test_build_sequence_guarantees_height_and_keeps_keys(self):
        keys = [{"t": i * 0.05, "yaw": float(i % 3),
                 "pitch": 25.0, "dist": 950.0}
                for i in range(81)]
        shot = {"shot_id": "shot-001", "start": 100.0,
                "end": 104.0,
                "camera": {"scene_keyframes": keys}}
        seq = rf.build_sequence(shot, (0.0, 0.0, 0.0))
        self.assertEqual(len(seq["cameraPosition"]), 81)
        for entry in seq["cameraPosition"]:
            self.assertGreaterEqual(
                entry["value"]["y"], rf.MIN_CAMERA_HEIGHT - 1e-6)

    def test_key_smoothing_keeps_count_and_endpoints(self):
        vals = [(float(i), float(i % 2) * 10.0, 0.0)
                for i in range(21)]
        out = rf._smooth_key_values(vals)
        self.assertEqual(len(out), len(vals))
        self.assertEqual(out[0], vals[0])
        self.assertEqual(out[-1], vals[-1])
        jitter = max(abs(out[i][1] - out[i - 1][1])
                      for i in range(1, len(out)))
        self.assertLess(jitter, 10.0)


class CacheTests(unittest.TestCase):
    def test_scan_file_roundtrip(self):
        kills = [{"event_id": 1, "time": 100.0, "killer": "A",
                  "victim": "B", "assisters": []}]
        with tempfile.TemporaryDirectory() as td:
            rofl = Path(td) / "JP1-123.rofl"
            rofl.write_bytes(b"rofl")
            saved = re_._save_scan_file(rofl, kills, 1800.0)
            self.assertIsNotNone(saved)
            data, note = re_._load_saved_scan_file(
                saved, expected_length=1800.0)
            self.assertIsNone(note)
            self.assertEqual(data["kills"][0]["killer"], "A")
            data2, _ = re_._load_saved_scan_file(
                saved, expected_length=900.0)
            self.assertIsNone(data2)  # different match rejected

    def test_trajectory_cache_hit_skips_sampling(self):
        rf._TRAJ_CACHE.clear()
        rf._TRAJ_LENGTH[0] = None
        os.environ.pop("MONTAGE_DISABLE_TRAJ_CACHE", None)
        samples = [(10.0, (0.0, 0.0, 0.0)),
                   (16.0, (1.0, 0.0, 1.0))]
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(
                rf, "_http", return_value={"length": 1800.0}), \
                mock.patch.object(
                    rf, "_selection_candidates",
                    return_value=["Yasuo"]), \
                mock.patch.object(
                    rf, "_sample_with_selection",
                    return_value=samples) as sampler, \
                mock.patch.object(
                    rf, "_traj_disk_path",
                    return_value=Path(tempfile.mkdtemp())
                    / "t.json"):
            first = rf.sample_trajectory("A", 10.0, 16.0,
                                         lambda m: None)
            second = rf.sample_trajectory("A", 10.0, 16.0,
                                          lambda m: None)
        self.assertEqual(first, second)
        self.assertEqual(sampler.call_count, 1)
        rf._TRAJ_CACHE.clear()
        rf._TRAJ_LENGTH[0] = None


if __name__ == "__main__":
    unittest.main()
