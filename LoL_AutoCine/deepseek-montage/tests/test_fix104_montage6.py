"""fix104: montage_6 実テスト指摘の回帰テスト。

AI連鎖timeout / 早送り / デスシーン混入 / 色見づらい。
既存テストは編集しない。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director, one_click, player_select


class TestFix104(unittest.TestCase):
    def test_ai_timeout_default_long_enough(self):
        self.assertGreaterEqual(ai_director.AI_TIMEOUT, 120)

    def test_ai_payload_chat_prefill_smaller_predict(self):
        payload = ai_director._ollama_payload("prompt", "qwen3:4b")
        self.assertIn("messages", payload)
        self.assertNotIn("prompt", payload)
        self.assertFalse(payload["stream"])  # _post側でstreaming化
        self.assertIn("<think>", payload["messages"][-1]["content"])
        self.assertLessEqual(payload["options"]["num_predict"], 1600)

    def test_rule_speed_ramp_not_fast_forward(self):
        ramp = one_click._speed_ramp(5.2, 4.0, False)
        speeds = [s["speed"] for s in ramp["segments"]]
        self.assertLessEqual(max(speeds), 1.12)
        ramp_f = one_click._speed_ramp(5.2, 4.0, True)
        self.assertLessEqual(
            max(s["speed"] for s in ramp_f["segments"]), 1.12)

    def test_death_annotation_and_window_trim(self):
        events = [
            {"type": "kill", "time": 100.0, "killer": "Me",
             "victim": "A"},
            {"type": "kill", "time": 100.8, "killer": "B",
             "victim": "Me"},
            {"type": "kill", "time": 200.0, "killer": "Me",
             "victim": "C"},
        ]
        kept, before, after = player_select.filter_events_for_player(
            events, "Me#TAG")
        self.assertEqual((before, after), (3, 2))
        self.assertAlmostEqual(
            kept[0]["protagonist_death_after_s"], 0.8)
        segment = one_click.build_music_segment(
            {"duration": 90.0, "bpm": 60.0,
             "beats": [float(i) for i in range(90)],
             "downbeats": [float(i) for i in range(0, 90, 4)],
             "energy_curve": [0.5] * 180},
            0.0, 26.0)
        plan = one_click.plan_shots(
            kept, segment, dict(one_click.DEFAULT_CONFIG),
            selected_kills=[kept[0]])
        shot = plan["shots"][0]
        # デス (100.8) の0.25秒前までに切れている
        self.assertLessEqual(shot["end"], 100.8 - 0.2)
        self.assertGreaterEqual(shot["end"], 100.6)

    def test_death_window_kill_deprioritized(self):
        kills = [
            {"type": "kill", "time": 100.0, "killer": "Me",
             "victim": "A", "protagonist_death_after_s": 0.8},
            {"type": "kill", "time": 300.0, "killer": "Me",
             "victim": "C"},
        ]
        segment = one_click.build_music_segment(
            {"duration": 90.0, "bpm": 60.0,
             "beats": [float(i) for i in range(90)],
             "downbeats": [float(i) for i in range(0, 90, 4)],
             "energy_curve": [0.5] * 180},
            0.0, 10.4)
        plan = one_click.plan_shots(
            kills, segment, dict(one_click.DEFAULT_CONFIG))
        anchors = [s["anchor_time"] for s in plan["shots"]]
        self.assertIn(300.0, anchors)

    def test_color_curves_near_neutral_and_flash_down(self):
        for name in ("warm", "greencut", "sun"):
            curves = one_click._build_lut_curves(name)
            self.assertNotIn("0.3/0.38", curves)
            self.assertNotIn("0.7/0.62", curves)
        self.assertLessEqual(
            one_click.DEFAULT_CONFIG["kill_flash_brightness"], 0.25)


if __name__ == "__main__":
    unittest.main()
