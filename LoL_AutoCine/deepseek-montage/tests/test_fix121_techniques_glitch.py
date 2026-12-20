"""fix121: new techniques execute, glitch detect, replay reason."""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import replay_detect as rd


class TestTechniquesExecute(unittest.TestCase):
    def test_new_technique_maps_to_kill_effect(self):
        self.assertEqual(
            ad.technique_kill_effect(["cam_orbit_sweep", "fx_edge_pop"]),
            "edge_pop")
        self.assertEqual(
            ad.technique_kill_effect(["fx_color_invert"]),
            "color_invert")
        self.assertIsNone(ad.technique_kill_effect(["push_in_cam"]))

    def test_render_effect_prefers_technique_over_old(self):
        shot = {"ai_techniques": ["fx_monochrome_flash"],
                "ai_kill_effect": "flash"}
        self.assertEqual(oc._effective_kill_effect(shot),
                         ("monochrome_flash", "fx_monochrome_flash"))
        # old coexists as fallback
        shot2 = {"ai_techniques": ["push_in_cam"],
                 "ai_kill_effect": "flash"}
        self.assertEqual(oc._effective_kill_effect(shot2),
                         ("flash", None))

    def test_build_shot_filters_executes_new_technique(self):
        shot = {"shot_id": "shot-001",
                "ai_techniques": ["fx_color_invert", "cam_whip_pan"],
                "ai_kill_effect": "none",
                "ai_flash_brightness": 0.15, "ai_shake": 0.5, "ai_punch": 0.1}
        cfg = dict(oc.DEFAULT_CONFIG, ai_required=True)
        filters = oc._build_shot_filters(shot, cfg, 2.0, 60)
        joined = ",".join(filters)
        self.assertIn("negate", joined)

    def test_correction_prompt_allows_new_ids(self):
        src = pathlib.Path(ad.__file__).read_text(encoding="utf-8")
        self.assertIn('"/".join(sorted(VALID_TECHNIQUES))', src)
        self.assertNotIn("orbit_cam等の造語は不可", src)

    def test_new_id_gate(self):
        # techniques without a new-prefix id are named missing
        self.assertTrue(any(
            t.startswith(ad.NEW_TECHNIQUE_PREFIXES)
            for t in ad.VALID_TECHNIQUES))
        src = pathlib.Path(ad.__file__).read_text(encoding="utf-8")
        self.assertIn("techniques_new", src)


class TestGlitch(unittest.TestCase):
    def test_detect_isolated(self):
        normal = bytes([100]) * 100
        foreign = bytes([10]) * 100
        frames = [normal, normal, foreign, normal, normal]
        self.assertEqual(oc.detect_isolated_frames(frames), [2])

    def test_no_false_positive_on_smooth(self):
        frames = [bytes([100 + i]) * 100 for i in range(6)]
        self.assertEqual(oc.detect_isolated_frames(frames), [])


class TestReplayReason(unittest.TestCase):
    def test_not_running_reason(self):
        out = rd.detect_current_replay(playback={})
        self.assertEqual(out["reason"], "playback_bad_length")
        self.assertIn("candidate_count", out)

    def test_no_match_reason(self):
        out = rd.detect_current_replay(
            playback={"length": 100}, recent=[], game_id=123)
        self.assertEqual(out["reason"], "game_id_no_match")
        self.assertEqual(out["game_id"], 123)
        self.assertEqual(out["candidate_count"], 0)


class TestBrightnessRestored(unittest.TestCase):
    def test_caps_restored(self):
        src = pathlib.Path(oc.__file__).read_text(encoding="utf-8")
        self.assertIn("0.020 * _st", src)
        self.assertIn("0.012 * _st", src)
        self.assertIn("round(0.30 * emph, 4)", src)


if __name__ == "__main__":
    unittest.main()
