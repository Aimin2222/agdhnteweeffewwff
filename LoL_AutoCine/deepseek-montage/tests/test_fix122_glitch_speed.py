"""fix122: glitch two-tier/fast repair, new-id gate removed,
REPLAY-DETECT to montage.log, playback stop, CPU/GPU bench,
RAW-FLICKER env-gated, ai_master/render_detail timings.

Note: test_fix121's test_new_id_gate asserted the fix121
techniques_new gate; fix122 removes that gate at Aimin's
direction (2026-12-20: new-id minimum-1 is not mandatory).
This file is the explicit spec change; the fix121 test file
itself is not edited.
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _src(mod):
    return pathlib.Path(mod.__file__).read_text(encoding="utf-8")


class TestGlitchTwoTier(unittest.TestCase):
    def test_strong_repaired_weak_logged(self):
        normal = bytes([100]) * 100
        strong = bytes([10]) * 100   # d=90, ratio 0 -> strong
        weak = bytes([80]) * 100     # d=20, ratio 0 -> weak
        frames = [normal, normal, strong, normal,
                  normal, weak, normal, normal]
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["strong"], [2])
        self.assertEqual(cls["weak"], [5])
        self.assertEqual(cls["hist"]["50+"], 1)
        self.assertEqual(cls["hist"]["20-30"], 1)
        # detect = strong only (repair set)
        self.assertEqual(oc.detect_isolated_frames(frames), [2])

    def test_ratio_boundary_weak(self):
        # d=40 but neighbours differ by 16 -> ratio 0.4:
        # old threshold hit, not strong (ratio >= 0.35)
        a = bytes([100]) * 100
        mid = bytes([60]) * 100
        b = bytes([116]) * 100
        cls = oc.classify_isolated_frames([a, a, mid, b, b])
        self.assertEqual(cls["strong"], [])
        self.assertEqual(cls["weak"], [2])

    def test_fast_repair_and_audio_copy(self):
        src = _src(oc)
        self.assertIn('"-deadline", "realtime"', src)
        self.assertIn('"-cpu-used", "8"', src)
        self.assertIn('"-map", "1:a?"', src)
        self.assertIn('cmd += ["-c:a", "copy"]', src)
        self.assertIn("_glitchfixed_s{len(glitches)}", src)
        self.assertIn("repair cache hit", src)
        # no post-repair re-detection in render path
        self.assertNotIn("remaining={_remain}", src)
        # parallel sources
        self.assertIn("ThreadPoolExecutor(max_workers=4) as _ex:\n"
                      "                _results", src)


class TestNewIdGateRemoved(unittest.TestCase):
    def test_cache_version_17(self):
        self.assertEqual(ad.CACHE_VERSION, 17)

    def test_old_only_techniques_pass(self):
        old = [t for t in sorted(ad.VALID_TECHNIQUES)
               if not t.startswith(ad.NEW_TECHNIQUE_PREFIXES)]
        self.assertGreaterEqual(len(old), 2)
        shot = {
            "tier": ad.VALID_TIERS[0], "lut": ad.VALID_LUTS[0],
            "camera_track_target": ad.VALID_TRACK_TARGETS[0],
            "transition_in": ad.VALID_TRANSITIONS[0],
            "skillshot_color": ad.VALID_SS_COLORS[0],
            "skillshot_timing": ad.VALID_SS_TIMINGS[0],
            "kill_effect": ad.VALID_KILL_EFFECTS[0],
            "beat_effect": ad.VALID_BEAT_EFFECTS[0],
            "camera_mode": "preset",
            "motion_blur": ad.VALID_MOTION_BLUR[0],
            "distance_band": "mid", "pitch_band": "mid",
            "height_transition":
                ad.VALID_HEIGHT_TRANSITIONS[0],
            "camera_preset": "push_in",
            "viewpoint_sequence": ["push_in"],
            "target_focus": {"killer": 0.7, "victim": 0.3},
            "target_focus_fallback": "killer_only",
            "capture_passes": [{
                "preset": "push_in", "distance_band": "mid",
                "pitch_band": "mid"}],
            "techniques": old[:2],
        }
        for f in ("camera_distance_mult", "camera_yaw_offset_deg",
                  "camera_pitch_deg", "punch_strength",
                  "speed_ramp_slow", "speed_ramp_fast",
                  "skillshot_emphasis", "saturation", "contrast",
                  "bloom_opacity", "shake", "flash_brightness",
                  "cinema_bar_fraction"):
            shot[f] = 1.0
        shot["camera_distance_mult"] = 1.1
        shot["camera_pitch_deg"] = 42.0
        missing = ad.missing_required_ai_fields(
            {"shots": [shot]}, 1)
        self.assertNotIn("shot-001:techniques_new", missing)
        self.assertNotIn("shot-001:techniques", missing)

    def test_prompt_no_minimum(self):
        src = _src(ad)
        self.assertNotIn("at least one cam_", src)
        self.assertNotIn("At least one cam_", src)


class TestReplayDetectLog(unittest.TestCase):
    def test_buffer_flush_wiring(self):
        ui = pathlib.Path(
            oc.__file__).with_name("one_click_ui.py").read_text(
                encoding="utf-8")
        self.assertIn("_replay_detect_buffer", ui)
        self.assertIn("pre_log_lines=_pre_log", ui)
        self.assertIn("for _line in self.pre_log_lines:", ui)
        self.assertIn("manual_selection", ui)
        self.assertIn("_buffer_replay_detect(", ui)


class TestPlaybackStop(unittest.TestCase):
    def test_finally_paused_only_when_filmed(self):
        src = _src(oc)
        self.assertIn('_state["actually_filmed"] = True', src)
        self.assertIn('{"paused": True}, timeout=3.0', src)
        self.assertIn("撮影後リプレイ再生を停止", src)


class TestBenchAndXfade(unittest.TestCase):
    def test_bench_cached(self):
        src = _src(oc)
        self.assertIn("gpu_bench.json", src)
        self.assertIn("30 * 86400", src)
        self.assertIn("[GPU-BENCH]", src)
        self.assertIn("MONTAGE_GPU_BENCH", src)

    def test_xfade_same_size_skip(self):
        src = _src(oc)
        self.assertIn("_same_size", src)
        self.assertIn('if _same_size:\n                '
                      '_gpu_norm = ""', src)


class TestTimingsAndFlickerEnv(unittest.TestCase):
    def test_ai_master_and_render_detail(self):
        src = _src(oc)
        self.assertIn('timings["ai_master"]', src)
        self.assertIn('v_timings["render_detail"]', src)
        for key in ("glitch_detect_repair", "shots",
                    "xfade_grade", "bgm_mix"):
            self.assertIn(f'"{key}"', src)

    def test_raw_flicker_env_gated(self):
        src = _src(oc)
        self.assertIn('os.environ.get("MONTAGE_RAW_FLICKER") '
                      '== "1"', src)
        self.assertIn("[RAW-FLICKER] skipped", src)


if __name__ == "__main__":
    unittest.main()
