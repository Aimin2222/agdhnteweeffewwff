"""fix110: AI-required all creative fields + quality execution layer."""
import unittest

from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import replay_film as rf
from montage_studio import video_critic as vc
from montage_studio.camera_presets import generate_preset_keys


def full_shot(preset="orbit_right"):
    return {
        "shot_id": "shot-001", "tier": "hot", "lut": "sun",
        "camera_preset": preset, "camera_distance_mult": 1.2,
        "camera_yaw_offset_deg": 10, "camera_pitch_deg": 45,
        "camera_track_target": "midpoint",
        "target_focus": {"killer": 0.6, "victim": 0.4},
        "target_focus_fallback": "killer_only",
        "punch_strength": 0.12, "transition_in": "fade",
        "speed_ramp_slow": 0.6, "speed_ramp_fast": 1.08,
        "skillshot_color": "gold", "skillshot_emphasis": 0.7,
        "saturation": 1.08, "contrast": 1.08,
        "bloom_opacity": 0.16, "shake": 0.8,
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
    }


class TestRequiredGate(unittest.TestCase):
    def test_full_shot_passes(self):
        self.assertEqual(
            ad.missing_required_ai_fields({"shots": [full_shot()]}),
            [])

    def test_each_creative_field_required(self):
        for field in ("tier", "lut", "camera_distance_mult",
                      "camera_track_target", "punch_strength",
                      "transition_in", "speed_ramp_slow",
                      "saturation", "contrast", "bloom_opacity",
                      "shake", "flash_brightness",
                      "cinema_bar_fraction"):
            row = full_shot(); del row[field]
            missing = ad.missing_required_ai_fields({"shots": [row]})
            self.assertTrue(any(field in m for m in missing), field)

    def test_preset_repeat3_flagged(self):
        rows = [full_shot() for _ in range(3)]
        missing = ad.missing_required_ai_fields({"shots": rows})
        self.assertTrue(any("repeat3" in m for m in missing))

    def test_preset_variety_passes(self):
        rows = [full_shot(p) for p in
                ("orbit_right", "push_in", "high_crane")]
        self.assertEqual(
            ad.missing_required_ai_fields({"shots": rows}), [])

    def test_master_fields_required(self):
        self.assertTrue(ad.missing_master_fields({}, 2))
        ok = {
            "music_interpretation": {"climax_time": 30.0,
                                     "drop_time": 25.0},
            "edit_plan": [{
                "shot_duration_seconds": 5.0,
                "pre_kill_seconds": 4.0, "cut_on": "beat",
                "kill_on": "downbeat", "transition_in": "fade",
                "transition_seconds": 0.1, "source": "replay"}],
            "output_plan": {"fade_in_seconds": 0.5,
                            "fade_out_seconds": 1.0,
                            "bgm_volume": 0.55, "game_volume": 0.9,
                            "beat_pulse": 0.5},
        }
        self.assertEqual(ad.missing_master_fields(ok, 1), [])


class TestBpm(unittest.TestCase):
    def _env(self, bpm):
        vals = [0.0] * 3000; t = 0.37
        while t < 30:
            vals[int(t * 100)] = 10.0; t += 60.0 / bpm
        return vals

    def test_fast_and_slow_tempos(self):
        for bpm in (60, 85, 120, 140, 170, 204):
            got, _phase = oc._bpm_from_onset_envelope(
                self._env(bpm), 100.0)
            self.assertIsNotNone(got, bpm)
            self.assertAlmostEqual(got, bpm, delta=4.0, msg=str(bpm))


class TestExecutionLayer(unittest.TestCase):
    def test_recording_lossless(self):
        req = rf.build_recording_request("C:/x/shot.webm", 10, 15)
        self.assertTrue(req["lossless"])

    def test_track_target_required(self):
        with self.assertRaises(rf.ReplayFilmError):
            rf.two_shot_focus((0, 0, 0), (100, 0, 100), None)
        with self.assertRaises(rf.ReplayFilmError):
            rf.blend_focus_track([(0, (0, 0, 0))], None, 0,
                                 mode=None)

    def test_coordinate_2list_rejected(self):
        shot = {"events": [{"position": [100, 200]}]}
        self.assertIsNone(rf._target_from_shot(shot))
        shot = {"events": [{"position": {"x": 100, "y": 200}}]}
        self.assertEqual(rf._target_from_shot(shot), (100.0, 0.0, 200.0))

    def test_dist_mult_required(self):
        with self.assertRaises(ValueError):
            generate_preset_keys("orbit_right", 4.0, 5.2, 60,
                                 dist_mult=None)
        keys = generate_preset_keys("orbit_right", 4.0, 5.2, 60,
                                    dist_mult=1.2)
        self.assertTrue(keys)

    def test_critic_no_baseexception_swallow(self):
        import inspect
        src = inspect.getsource(vc.critic_round)
        self.assertNotIn("BaseException", src)

    def test_final_crf(self):
        self.assertLessEqual(oc.DEFAULT_CONFIG["crf"], 14)


if __name__ == "__main__":
    unittest.main()
