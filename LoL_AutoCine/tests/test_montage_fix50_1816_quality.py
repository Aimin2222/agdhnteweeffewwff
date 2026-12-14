import unittest

from montage_studio import game_recording, presentation
from montage_studio.live_capture import capture_selection
from montage_studio.production_render import effect_filter


def shot(sid, start, kills=1, finale=False):
    events = [{"role": "kill", "output_frame": start + 300,
               "victim": "V", "killer": "K"}] * kills
    return {"shot_id": sid, "output_start": start,
            "output_end": start + 600, "events": events,
            "anchor_output": start + 300,
            "finale_tail": finale}


class ColorTests(unittest.TestCase):
    def test_grade_back_from_orange(self):
        # fix56 re-warmed from the fix50 neutral point after
        # 0153 measured blue-grey; saturation down, background
        # hues desaturated in the render chain instead.
        g = presentation.UNIFIED_GRADE
        self.assertEqual(g["balance"], (0.10, -0.015, -0.12))
        self.assertEqual(g["saturation"], 0.84)  # fix56

    def test_render_chain_mirror(self):
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.38, "accent": 0.34},
            shot("s", 0))
        self.assertIn("saturation=0.84", vf)
        self.assertIn("rm=0.10", vf)
        self.assertIn("bm=-0.12", vf)
        self.assertIn("huesaturation=colors=g+y", vf)


class MixedTests(unittest.TestCase):
    def test_auto_films_finale_and_highlight_only(self):
        plan = {"shots": [shot("a", 0), shot("b", 600, kills=3),
                          shot("c", 1200), shot("d", 1800, finale=True)],
                "capture_handoff": {"shots": [
                    {"shot_id": s, "status": "WAIT_LIVE_EVIDENCE"}
                    for s in "abcd"]}}
        sel = capture_selection(plan, "auto")
        chosen = {r["shot_id"]: r["capture_role"]
                  for r in sel if r["selected"]}
        self.assertEqual(chosen, {"b": "highlight", "d": "finale"})


class SkillEmphasisTests(unittest.TestCase):
    def test_highlight_glow_and_push_in(self):
        row = {"tier": "hot", "energy": 0.9, "index": 0,
               "bpm": 150, "is_final": True, "multi_kill": True}
        pres = presentation.build_presentation(
            shot("s", 0, kills=2, finale=True), row,
            beat_frames=[0, 24, 48])
        self.assertGreaterEqual(pres["glow"]["kill_boost"], 0.08)
        self.assertEqual(pres["glow"]["haze"], 0.15)
        if "beat_motion" in pres:
            self.assertGreater(pres["beat_motion"]["zoom"], 0.02)


class GameRecordingPlanTests(unittest.TestCase):
    def test_plan_and_convert(self):
        plan = game_recording.plan_game_recording_takes(
            [("shot-001", 100.0, 110.0)], "/tmp/x")
        take = plan["takes"][0]
        self.assertTrue(take["request"]["enforceFrameRate"])
        self.assertEqual(take["expected_seconds"], 10.0)
        args = game_recording.convert_args("ffmpeg", "a.webm", "b.mp4")
        self.assertIn("libx264", args)


if __name__ == "__main__":
    unittest.main()
