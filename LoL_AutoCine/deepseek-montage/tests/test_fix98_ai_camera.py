"""fix98: AI decides camera preset/angle/pitch/distance/track
target per shot; program clamps to safe bounds. HUD hide mandatory.
"""
import unittest
from unittest import mock

from montage_studio import ai_director, replay_film as rf
from montage_studio.camera_presets import generate_preset_keys


def _plan():
    return {"music": {"bpm": 120, "duration": 30, "climax_t": 20},
            "shots": [{"shot_id": "shot-001", "anchor_time": 104.0,
                       "output_start": 0.0, "output_end": 5.2,
                       "events": [{"killer": "Aimin",
                                   "victim": "Victim"}]}]}


class AiCameraValidateTests(unittest.TestCase):
    def test_ai_camera_fields_clamped(self):
        plan = ai_director._validate_and_apply(_plan(), {
            "mood": "energetic",
            "shots": [{"shot_id": "shot-001",
                       "camera_preset": "push_in",
                       "camera_yaw_offset_deg": 999,
                       "camera_pitch_deg": 5,
                       "camera_distance_mult": 9.0,
                       "camera_track_target": "victim"}]})
        shot = plan["shots"][0]
        self.assertEqual(shot["ai_camera_preset"], "push_in")
        self.assertEqual(shot["ai_camera_yaw_offset_deg"], 30.0)
        self.assertEqual(shot["ai_camera_pitch_deg"], 40.0)
        self.assertEqual(shot["ai_camera_distance_mult"], 1.35)
        self.assertEqual(shot["ai_camera_track_target"], "victim")

    def test_invalid_track_target_ignored(self):
        plan = ai_director._validate_and_apply(_plan(), {
            "shots": [{"shot_id": "shot-001",
                       "camera_track_target": "minimap"}]})
        self.assertNotIn("ai_camera_track_target", plan["shots"][0])

    def test_prompt_asks_ai_camera(self):
        prompt = ai_director._build_prompt(_plan())
        for field in ("camera_yaw_offset_deg", "camera_pitch_deg",
                      "camera_track_target", "killer=Aimin",
                      "victim=Victim", "HUDはプログラム側で必ず消す"):
            self.assertIn(field, prompt)


class PresetAngleTests(unittest.TestCase):
    def test_yaw_offset_and_pitch_applied_clamped(self):
        keys = generate_preset_keys(
            "orbit_right", kill_rel=4.0, total_dur=5.2, fps=30,
            yaw_offset_deg=20.0, pitch_deg=55.0)
        self.assertGreater(keys[0]["yaw"], 20.0)
        self.assertTrue(all(40.0 <= k["pitch"] <= 60.0 for k in keys))
        wild = generate_preset_keys(
            "orbit_right", kill_rel=4.0, total_dur=5.2, fps=30,
            yaw_offset_deg=999.0, pitch_deg=999.0)
        self.assertLessEqual(wild[0]["yaw"], 36.0)
        self.assertTrue(all(k["pitch"] <= 60.0 for k in wild))


class TrackModeTests(unittest.TestCase):
    def setUp(self):
        self.killer = [(100.0 + i, (0.0, 0.0, 0.0)) for i in range(6)]
        self.victim = [(102.0 + i, (1000.0, 0.0, 0.0))
                       for i in range(3)]

    def test_protagonist_ignores_victim(self):
        out = rf.blend_focus_track(
            self.killer, self.victim, 104.0, mode="protagonist")
        self.assertTrue(all(p[0] == 0.0 for _t, p in out))

    def test_victim_primary_with_coverage(self):
        out = rf.blend_focus_track(
            self.killer, self.victim, 104.0, mode="victim")
        # whole shot covered, victim-side near the kill
        self.assertEqual(out[0][0], 100.0)
        self.assertEqual(out[-1][0], 105.0)
        near = [p for t, p in out if t == 104.0][0]
        self.assertGreater(near[0], 500.0)

    def test_unknown_mode_defaults_midpoint(self):
        out = rf.blend_focus_track(
            self.killer, self.victim, 104.0, mode="bogus")
        near = [p for t, p in out if t == 104.0][0]
        self.assertAlmostEqual(near[0], 420.0, delta=1.0)


class HudMandatoryTests(unittest.TestCase):
    def test_unconfirmed_hide_raises_with_saved(self):
        state = {k: True for k in rf.HUD_FLAGS}

        def fake_http(method, path, payload=None, timeout=3.0):
            if method == "GET":
                return dict(state)
            return {}  # write silently ignored by client

        with mock.patch.object(rf, "_http", fake_http):
            with self.assertRaises(rf.ReplayFilmError) as ctx:
                rf._hide_hud(lambda m: None)
        self.assertTrue(ctx.exception.saved_hud["interfaceAll"])


if __name__ == "__main__":
    unittest.main()
