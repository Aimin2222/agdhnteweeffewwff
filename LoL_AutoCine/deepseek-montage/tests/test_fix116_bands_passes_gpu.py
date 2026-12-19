"""fix116: bands/height/capture_passes/catalog/GPU/flicker."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad
from montage_studio import camera_presets as cp
from montage_studio import one_click as oc


def _shot(**over):
    row = {
        "tier": "hot", "lut": "warm",
        "camera_preset": "push_in",
        "camera_distance_mult": 0.9,
        "camera_yaw_offset_deg": 0, "camera_pitch_deg": 30,
        "camera_track_target": "midpoint",
        "target_focus": {"killer": 0.7, "victim": 0.3},
        "target_focus_fallback": "raise",
        "punch_strength": 0.1, "transition_in": "zoomin",
        "speed_ramp_fast": 1.08, "speed_ramp_slow": 0.6,
        "skillshot_color": "cyan", "skillshot_timing": "kill",
        "skillshot_emphasis": 0.8, "saturation": 1.08,
        "contrast": 1.08, "bloom_opacity": 0.16, "shake": 0.5,
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "zoom_punch", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "close", "pitch_band": "low",
        "height_transition": "falling",
        "capture_passes": [
            {"preset": "push_in", "distance_band": "close",
             "pitch_band": "low"},
            {"preset": "high_crane", "distance_band": "far",
             "pitch_band": "high"}],
        "techniques": ["push_in_cam", "skill_glow",
                       "slow_motion"],
    }
    row.update(over)
    return row


class TestFix116(unittest.TestCase):
    def test_required_bands_passes_ok(self):
        self.assertEqual(
            ad.missing_required_ai_fields({"shots": [_shot()]}, 1),
            [])

    def test_band_recategorised_from_numeric(self):
        bad = _shot(camera_distance_mult=1.3)
        missing = ad.missing_required_ai_fields(
            {"shots": [bad]}, 1)
        self.assertEqual(missing, [])
        self.assertEqual(bad["distance_band"], "far")

    def test_capture_passes_required(self):
        bad = _shot(capture_passes=[])
        missing = ad.missing_required_ai_fields(
            {"shots": [bad]}, 1)
        self.assertTrue(any("capture_passes" in m
                            for m in missing))

    def test_diversity_problems(self):
        rows = [_shot() for _ in range(6)]
        problems = ad.diversity_problems(rows)
        self.assertIn("distance_band_unique<2", problems)
        self.assertIn("viewpoint_combo_unique<3", problems)
        varied = [
            _shot(distance_band="close", pitch_band="low",
                  viewpoint_sequence=["push_in"]),
            _shot(distance_band="far", pitch_band="high",
                  viewpoint_sequence=["high_crane"],
                  height_transition="rising"),
            _shot(distance_band="mid", pitch_band="mid",
                  viewpoint_sequence=["orbit_left"],
                  height_transition="none"),
            _shot(distance_band="close", pitch_band="high",
                  viewpoint_sequence=["low_hero"],
                  height_transition="falling"),
            _shot(distance_band="far", pitch_band="low",
                  viewpoint_sequence=["wide_establish"],
                  height_transition="rising"),
            _shot(distance_band="mid", pitch_band="high",
                  viewpoint_sequence=["pull_back"],
                  height_transition="none"),
        ]
        self.assertEqual(ad.diversity_problems(varied), [])

    def test_catalog_in_shot_prompt(self):
        prompt = ad.build_shot_prompt(
            {"kill_order": [0], "edit_plan": [{}],
             "music_start": 0, "music_duration": 10},
            [{"time": 1.0}], 0, [])
        for word in ("capture_passes", "distance_band",
                     "height_transition", "Premiere",
                     "DaVinci Resolve", "lolnam",
                     "実行不可"):
            self.assertIn(word, prompt)

    def test_height_transition_keys(self):
        base = cp.generate_preset_keys(
            "orbit_right", 2.0, 4.0, 60, dist_mult=1.1,
            pitch_deg=40)
        fall = cp.generate_preset_keys(
            "orbit_right", 2.0, 4.0, 60, dist_mult=1.1,
            pitch_deg=40, height_transition="falling")
        self.assertLess(fall[-1]["pitch"], base[-1]["pitch"] - 5)

    def test_enc_args_gpu_or_fallback(self):
        args = oc._enc_args(final=True, cfg={"crf": 14,
                                             "preset": "medium"})
        self.assertIn(args[1], ("h264_nvenc", "libx264"))
        if oc._gpu_state()["nvenc"]:
            self.assertEqual(args[1], "h264_nvenc")
            self.assertEqual(oc._hwaccel_args(),
                             ["-hwaccel", "cuda"])

    def test_pulse_clamp(self):
        bp = oc._beat_params([0.0, 0.3, 0.6], strength=1.0)
        self.assertTrue(bp["brightness_expr"].startswith("0.0200"))
        center, amp, ca = oc._skillshot_pulse(
            {"ai_skillshot_emphasis": 1.0,
             "ai_skillshot_timing": "kill"}, 2.0)
        self.assertLessEqual(amp, 0.30)
        self.assertLessEqual(ca, 6)

    def test_measure_flicker_synthetic(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "f.mp4")
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-nostats",
                 "-f", "lavfi", "-i",
                 "testsrc2=size=320x180:rate=30:duration=1",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", path],
                check=True, capture_output=True)
            out = oc.measure_flicker(path)
        self.assertIsNotNone(out["luma_jump_p95"])
        self.assertIsNotNone(out["ssim_min"])


if __name__ == "__main__":
    unittest.main()
