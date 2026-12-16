"""fix100: 主人公だけ映る問題。2人（主人公+被害者）が入る構図保証。"""
import math
import unittest

from montage_studio import one_click as oc
from montage_studio import replay_film as rf


def _shot(mode="protagonist"):
    return {"shot_id": "shot-001", "start": 100.0, "end": 105.2,
            "ai_camera_track_target": mode,
            "camera": {"scene_keyframes": [
                {"t": i * 0.15, "yaw": 0.0, "pitch": 45.0,
                 "dist": 950.0} for i in range(36)]}}


class TwoShotTests(unittest.TestCase):
    def setUp(self):
        self.killer = [(100.0 + i * 0.5, (0.0, 0.0, 0.0))
                       for i in range(12)]
        self.victim = [(100.0 + i * 0.5, (600.0, 0.0, 0.0))
                       for i in range(12)]

    def test_focus_between_both_in_every_mode(self):
        for mode in ("protagonist", "midpoint", "victim"):
            f = rf.two_shot_focus((0, 0, 0), (600, 0, 0), mode)
            self.assertGreater(f[0], 150.0, mode)
            self.assertLess(f[0], 450.0, mode)

    def test_distance_pulled_back_for_two_shot(self):
        # ADC kill separation ~600: old 950/FOV40 was solo close-up
        self.assertGreaterEqual(rf.two_shot_distance(600.0, 950.0),
                                1600.0)
        self.assertGreater(rf.two_shot_distance(1000.0, 950.0),
                           rf.two_shot_distance(300.0, 950.0))
        self.assertLessEqual(rf.two_shot_distance(5000.0, 950.0),
                             2300.0)

    def test_sequence_focus_and_distance(self):
        seq = rf.build_sequence(
            _shot("protagonist"), (0.0, 0.0, 0.0),
            killer_track=self.killer, victim_track=self.victim)
        # camera south of focus: x = focus x (yaw 0), focus between
        xs = [k["value"]["x"] for k in seq["cameraPosition"]]
        self.assertTrue(all(150.0 < x < 450.0 for x in xs), xs)
        # distance from focus >= two-shot floor, not 950
        for k in seq["cameraPosition"]:
            v = k["value"]
            dist = math.sqrt((v["x"] - 228.0) ** 2 + v["y"] ** 2
                             + v["z"] ** 2)
            self.assertGreaterEqual(dist, 1500.0)


class DirectionJsonTests(unittest.TestCase):
    def test_record_and_path(self):
        plan = {"ai_master": {"music_start": 0.0,
                              "kill_order": [0, 1],
                              "reason": "test"},
                "ai_director": {"enabled": True,
                                "model": "qwen3:4b"},
                "shots": [{"shot_id": "shot-001",
                           "anchor_time": 166.5,
                           "ai_camera_preset": "push_in",
                           "ai_camera_track_target": "midpoint",
                           "ai_lut": "sun",
                           "events": [{"time": 166.5,
                                       "killer": "A",
                                       "victim": "B"}]}]}
        rec = oc.build_direction_record(
            plan, {"mood": "cinematic", "reason": "test"},
            {"start": 0.0, "end": 23.4},
            {"replayonly": "/tmp/out/montage_5_replayonly.mp4",
             "multiangle": "/tmp/out/montage_5_multiangle.mp4"},
            {"replayonly": {"output": "x", "critic": {"evaluated": 4}}},
            {"target_player": "A"}, "song.mp3")
        self.assertEqual(rec["directed_by"], "ai_master")
        self.assertEqual(rec["shots"][0]["ai_direction"]
                         ["ai_camera_preset"], "push_in")
        self.assertEqual(rec["shots"][0]["events"][0]["victim"], "B")
        path = oc.direction_json_path(
            {"replayonly": "/tmp/out/montage_5_replayonly.mp4"})
        self.assertEqual(path.name, "montage_5_direction.json")
        self.assertEqual(path.parent.name, "out")


if __name__ == "__main__":
    unittest.main()
