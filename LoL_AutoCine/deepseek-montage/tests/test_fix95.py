"""fix95: kill position target {x,y}, DOR position enrich, critic clamp, ms/s."""
import json, tempfile, unittest
from pathlib import Path
from montage_studio import replay_film, replay_events, one_click, video_critic

class Fix95Tests(unittest.TestCase):
    def test_target_xy_map_coords(self):
        shot = {"events": [{"position": {"x": 12197, "y": 1560}}]}
        self.assertEqual(replay_film._target_from_shot(shot),
                         (12197.0, 0.0, 1560.0))
    def test_target_xz_and_no_camera_fallback(self):
        shot = {"events": [{"position": {"x": 10, "z": 20}}]}
        self.assertEqual(replay_film._target_from_shot(shot), (10.0, 0.0, 20.0))
        render = {"cameraPosition": {"x": 1, "y": 2, "z": 3},
                  "selectionOffset": {"x": 0, "y": 0, "z": 0}}
        self.assertIsNone(replay_film._target_from_shot({"events": []}, render))
    def test_enrich_positions_time_match_guard(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "match1"; folder.mkdir()
            frames = [{"events": [
                {"type": "CHAMPION_KILL", "timestamp": int(t * 1000),
                 "position": {"x": 1000 + t, "y": 2000 + t}}
                for t in (100.0, 200.0, 300.0, 400.0)]}]
            (folder / "matchDetail.json").write_text(json.dumps(
                {"matchDetail": {}, "matchTimeline": {"frames": frames}}))
            kills = [{"time": t, "position": None}
                     for t in (100.2, 199.8, 300.1, 400.0)]
            n = replay_events.enrich_kill_positions(kills, None, [d], [])
            self.assertEqual(n, 4)
            self.assertEqual(kills[0]["position"], {"x": 1100.0, "y": 2100.0})
            other = [{"time": t, "position": None}
                     for t in (10.0, 20.0, 30.0, 40.0)]
            self.assertEqual(
                replay_events.enrich_kill_positions(other, None, [d], []), 0)
            self.assertIsNone(other[0]["position"])
    def test_timeline_ms_prescan(self):
        tl = {"frames": [{"events": [
            {"type": "CHAMPION_KILL", "timestamp": 60000,
             "killerId": 1, "victimId": 2, "position": {"x": 1, "y": 2}},
            {"type": "CHAMPION_KILL", "timestamp": 239696,
             "killerId": 1, "victimId": 2, "position": {"x": 3, "y": 4}}]}]}
        ev = one_click._events_from_timeline(tl)
        times = sorted(e["time"] for e in ev if e.get("type") == "kill")
        self.assertEqual(times, [60.0, 239.696])
    def test_xfade_rebases_pts(self):
        import inspect
        src = inspect.getsource(one_click._xfade_chain)
        self.assertIn("setpts=PTS-STARTPTS,settb=AVTB", src)
    def test_critic_frame_clamp_source(self):
        import inspect
        src = inspect.getsource(video_critic.extract_shot_frames)
        self.assertIn("_probe_duration", src)
        self.assertIn("video_dur - 0.15", src)
        self.assertIn("st_size < 200",
                      inspect.getsource(video_critic._extract_frame))
if __name__ == "__main__":
    unittest.main()
