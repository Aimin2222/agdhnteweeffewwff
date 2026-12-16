"""fix105: montage_7 (purple YUV bloom, close/high camera,
fast-forward, recording folder without mp4, AI-MASTER JSON
failure -> rule fallback completion)."""
import json
import unittest
from unittest import mock

from montage_studio import ai_director, killscene, one_click as oc
from montage_studio.camera_presets import generate_preset_keys


class PurpleBloomTests(unittest.TestCase):
    def test_bloom_blend_runs_in_gbrp_not_yuv(self):
        import inspect
        src = inspect.getsource(oc._grade_final_video)
        self.assertIn("format=gbrp,split", src)
        src2 = inspect.getsource(oc._render_shot_base)
        self.assertIn("format=gbrp,split", src2)
        # no program tint curves / colorbalance in shot render
        self.assertNotIn("_build_lut_curves", src2)


class AiJsonRepairTests(unittest.TestCase):
    def test_truncated_and_trailing_comma(self):
        out = ai_director._loads_ai_json(
            '{"mood": "dramatic", "kill_order": [1, 2,], '
            '"reason": "abc')
        self.assertEqual(out["kill_order"], [1, 2])

    def test_master_retries_once_on_json_failure(self):
        fake = {"mood": "dramatic", "music_start": 40.0,
                "music_duration": 26.0,
                "kill_order": [0, 1, 2, 3, 4],
                "shots": [{}] * 5, "reason": "x"}
        kills = [{"time": 100.0 * (i + 1)} for i in range(6)]
        analysis = {"duration": 90.0, "bpm": 60.0,
                    "energy_curve": [0.5] * 180,
                    "beats": [float(i) for i in range(90)],
                    "downbeats": [float(i) for i in range(0, 90, 4)]}
        with mock.patch.object(ai_director, "_cache_get",
                               return_value=None), \
                mock.patch.object(ai_director, "_cache_set"), \
                mock.patch.object(
                    ai_director, "_ask_ollama",
                    side_effect=[ValueError("bad json"), fake]) as ask:
            plan = ai_director.ask_ai_master_plan(
                analysis, kills, {}, progress=lambda m: None)
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(plan["kill_order"], [0, 1, 2, 3, 4])


class CameraWideTests(unittest.TestCase):
    def test_presets_start_wide_and_push_at_kill(self):
        for preset in ("orbit_right", "push_in", "wide_establish"):
            keys = generate_preset_keys(
                preset, kill_rel=4.0, total_dur=5.2, fps=30)
            self.assertGreaterEqual(keys[0]["dist"], 1900.0, preset)
            self.assertLess(keys[-1]["dist"], keys[0]["dist"],
                            preset)

    def test_ai_colour_flash_clamps(self):
        plan = {"shots": [{"shot_id": "shot-001"}]}
        ai_director._validate_and_apply(plan, {"shots": [{
            "shot_id": "shot-001", "flash_brightness": 0.52,
            "bloom_opacity": 0.34}]})
        shot = plan["shots"][0]
        self.assertLessEqual(shot["ai_flash_brightness"], 0.25)
        self.assertLessEqual(shot["ai_bloom_opacity"], 0.25)


class RecordingFolderTests(unittest.TestCase):
    def test_mp4_in_subfolder_found(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td) / "clips"
            sub.mkdir()
            (Path(td) / "TotalEvents.json").write_text("{}")
            (sub / "full.mp4").write_bytes(b"x" * 10)
            video, _ctx = killscene.resolve_recording_input(td)
            self.assertTrue(video.endswith("full.mp4"))


class AiRequiredConfigTests(unittest.TestCase):
    def test_ai_required_sanitized(self):
        cfg = oc._sanitize_cfg({"ai_required": True})
        self.assertTrue(cfg["ai_required"])
        self.assertFalse(oc.DEFAULT_CONFIG["ai_required"])


if __name__ == "__main__":
    unittest.main()
