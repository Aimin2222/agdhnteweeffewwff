"""fix99: AI directs everything (music/kills/camera/effects);
program only clamps and executes. Rules are fallback only."""
import unittest
from unittest import mock

from montage_studio import ai_director, one_click

ANALYSIS = {
    "duration": 90.0, "bpm": 120.0,
    "beats": [float(i) for i in range(91)],
    "downbeats": [float(i) for i in range(0, 91, 4)],
    "energy_curve": [0.3] * 100 + [0.9] * 40 + [0.4] * 40,
}
KILLS = [{"time": 100.0 + 100 * i, "type": "kill",
          "skillshot": i == 3, "multi_kill_count": 2 if i == 4 else 1,
          "killer": "Aimin", "victim": f"V{i}"} for i in range(6)]
CFG = {"target_duration_seconds": (20.0, 40.0),
       "pre_kill_seconds": 4.0, "post_kill_seconds": 1.2,
       "ai_director": True}


class MasterValidateTests(unittest.TestCase):
    def test_ai_music_and_order_kept_clamped(self):
        plan = ai_director.validate_master_plan({
            "mood": "energetic", "music_start": 52.2,
            "music_duration": 26.0, "kill_order": [3, 1, 4, 0, 5],
            "shots": [{"tier": "medium"}] * 5,
            "reason": "構成"}, ANALYSIS, KILLS, CFG)
        self.assertIsNotNone(plan)
        # snapped to nearest downbeat (52), AI duration kept
        self.assertEqual(plan["music_start"], 52.0)
        self.assertEqual(plan["music_duration"], 26.0)
        self.assertEqual(plan["kill_order"], [3, 1, 4, 0, 5])
        self.assertEqual(plan["shots"][4]["shot_id"], "shot-005")

    def test_out_of_range_clamped_not_rejected(self):
        plan = ai_director.validate_master_plan({
            "music_start": 999.0, "music_duration": 999.0,
            "kill_order": [0, 0, 99, "x", 2]}, ANALYSIS, KILLS, CFG)
        self.assertIsNotNone(plan)
        self.assertLessEqual(
            plan["music_start"] + plan["music_duration"], 90.0)
        self.assertEqual(plan["kill_order"], [0, 2])

    def test_unusable_returns_none_for_rule_fallback(self):
        for bad in (None, {}, {"music_start": 1},
                    {"music_start": 1, "music_duration": 26,
                     "kill_order": []},
                    {"music_start": 1, "music_duration": 26,
                     "kill_order": [99]}):
            self.assertIsNone(ai_director.validate_master_plan(
                bad, ANALYSIS, KILLS, CFG))

    def test_overflow_keeps_opening_and_finale(self):
        plan = ai_director.validate_master_plan({
            "music_start": 0.0, "music_duration": 20.0,
            "kill_order": [0, 1, 2, 3, 4, 5]},
            ANALYSIS, KILLS, CFG)
        # 20s / 5.2s = 3 shots; AI opening+finale survive
        self.assertEqual(len(plan["kill_order"]), 3)
        self.assertEqual(plan["kill_order"][0], 0)
        self.assertEqual(plan["kill_order"][-1], 5)

    def test_prompt_gives_ai_everything(self):
        prompt = ai_director.build_master_prompt(
            ANALYSIS, KILLS, CFG)
        for field in ("music_start", "music_duration",
                      "kill_order", "camera_preset",
                      "camera_track_target", "skillshot_emphasis",
                      "saturation", "speed_ramp_fast",
                      "speed_ramp_slow", "全ての演出",
                      "プログラムは撮影・HUD消し"):
            self.assertIn(field, prompt)


class MasterApplyTests(unittest.TestCase):
    def test_plan_shots_keeps_ai_order_and_finale(self):
        segment = one_click.build_music_segment(ANALYSIS, 52.0, 26.0)
        self.assertEqual(segment["selection_reason"], "ai_master")
        self.assertTrue(segment["beats_in"])
        selected = [KILLS[i] for i in (3, 1, 4, 0, 5)]
        plan = one_click.plan_shots(
            KILLS, segment, dict(one_click.DEFAULT_CONFIG),
            selected_kills=selected)
        times = [s["anchor_time"] for s in plan["shots"]]
        self.assertEqual(times, [400.0, 200.0, 500.0, 100.0, 600.0])
        self.assertTrue(plan["shots"][-1]["is_finale"])
        self.assertFalse(plan["shots"][0]["is_finale"])

    def test_master_shots_apply_all_fields_clamped(self):
        segment = one_click.build_music_segment(ANALYSIS, 52.0, 26.0)
        plan = one_click.plan_shots(
            KILLS, segment, dict(one_click.DEFAULT_CONFIG),
            selected_kills=[KILLS[3], KILLS[4]])
        master = {"music_start": 52.0, "music_duration": 26.0,
                  "kill_order": [3, 4], "mood": "energetic",
                  "reason": "r",
                  "shots": [
                      {"tier": "hot", "lut": "sun",
                       "camera_preset": "push_in",
                       "camera_yaw_offset_deg": 999,
                       "saturation": 9.0, "contrast": 0.1,
                       "speed_ramp_fast": 9.0,
                       "speed_ramp_slow": 0.1,
                       "skillshot_emphasis": 0.9},
                      {"tier": "hot"}]}
        plan = ai_director.apply_master_shots(plan, master)
        shot = plan["shots"][0]
        self.assertEqual(shot["ai_camera_yaw_offset_deg"], 30.0)
        self.assertEqual(shot["ai_saturation"], 1.80)
        self.assertEqual(shot["ai_contrast"], 0.90)
        self.assertEqual(shot["ai_speed_fast"], 1.40)
        self.assertEqual(shot["ai_skillshot_emphasis"], 0.9)
        segs = shot["speed_ramp"]["segments"]
        self.assertEqual(segs[0]["speed"], 1.40)
        self.assertEqual(segs[1]["speed"], 0.50)
        self.assertEqual(plan["ai_master"]["kill_order"], [3, 4])

    def test_ask_master_uses_ai_result(self):
        fake = {"mood": "dramatic", "music_start": 40.0,
                "music_duration": 26.0,
                "kill_order": [0, 1, 2, 3, 4],
                "shots": [{}] * 5, "reason": "x"}
        with mock.patch.object(ai_director, "_cache_get",
                               return_value=None), \
                mock.patch.object(ai_director, "_cache_set"), \
                mock.patch.object(ai_director, "_ask_ollama",
                                  return_value=fake):
            plan = ai_director.ask_ai_master_plan(
                ANALYSIS, KILLS, CFG, progress=lambda m: None)
        self.assertEqual(plan["music_start"], 40.0)
        self.assertEqual(plan["kill_order"], [0, 1, 2, 3, 4])

    def test_ask_master_failure_falls_back(self):
        with mock.patch.object(ai_director, "_cache_get",
                               return_value=None), \
                mock.patch.object(
                    ai_director, "_ask_ollama",
                    side_effect=RuntimeError("ollama down")):
            self.assertIsNone(ai_director.ask_ai_master_plan(
                ANALYSIS, KILLS, CFG, progress=lambda m: None))

    def test_copied_example_order_retries_once(self):
        bad = {"music_start": 52.0, "music_duration": 26.0,
               "kill_order": [3, 7, 12, 20, 29], "shots": [{}] * 5}
        good = {"music_start": 40.0, "music_duration": 26.0,
                "kill_order": [0, 1, 2, 3, 4], "shots": [{}] * 5}
        with mock.patch.object(ai_director, "_cache_get",
                               return_value=None), \
                mock.patch.object(ai_director, "_cache_set"), \
                mock.patch.object(ai_director, "_ask_ollama",
                                  side_effect=[bad, good]) as ask:
            plan = ai_director.ask_ai_master_plan(
                ANALYSIS, KILLS, CFG, progress=lambda m: None)
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(plan["kill_order"], [0, 1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
