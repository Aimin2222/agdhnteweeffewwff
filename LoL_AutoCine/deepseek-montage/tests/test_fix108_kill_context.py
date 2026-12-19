import unittest
from unittest import mock

from montage_studio import replay_film as rf


def _shot(**kw):
    shot = {"shot_id": "shot-001", "start": 10.0, "end": 16.2,
            "anchor_time": 15.0,
            "events": [{"killer": "A", "victim": "B", "time": 15.0}]}
    shot.update(kw)
    return shot


class KillContextTests(unittest.TestCase):
    def test_trajectory_killer_only(self):
        shot = _shot(ai_target_focus={"killer": 0.7, "victim": 0.3},
                     ai_target_focus_fallback="killer_only")
        def fake(name, s, e, progress=print):
            if name == "A":
                return [(10.0, (0.0, 0.0, 0.0)),
                        (16.0, (600.0, 0.0, 300.0))]
            raise rf.ReplayFilmError("victim died")
        with mock.patch.object(rf, "sample_trajectory", fake):
            ctx = rf._build_kill_context(shot, lambda m: None)
        self.assertEqual(ctx["target_source"], "trajectory_killer")
        self.assertGreater(ctx["target"][0], 0)
        self.assertIsNone(ctx["victim_track"])

    def test_trajectory_two_shot_ai_weights(self):
        def fake(name, s, e, progress=print):
            base = 0.0 if name == "A" else 1000.0
            return [(10.0, (base, 0.0, base)),
                    (16.0, (base, 0.0, base))]
        shot = _shot(ai_target_focus={"killer": 0.25, "victim": 0.75})
        with mock.patch.object(rf, "sample_trajectory", fake):
            ctx = rf._build_kill_context(shot, lambda m: None)
        self.assertEqual(ctx["target_source"], "trajectory_two_shot")
        self.assertAlmostEqual(ctx["target"][0], 750.0)

    def test_one_sided_without_fallback_raises(self):
        def fake(name, s, e, progress=print):
            if name == "A":
                return [(10.0, (0.0, 0.0, 0.0)),
                        (16.0, (600.0, 0.0, 300.0))]
            raise rf.ReplayFilmError("victim died")
        shot = _shot(ai_target_focus={"killer": 0.7, "victim": 0.3})
        with mock.patch.object(rf, "sample_trajectory", fake):
            with self.assertRaises(rf.ReplayFilmError):
                rf._build_kill_context(shot, lambda m: None)

    def test_all_fail_raises(self):
        def fail(name, s, e, progress=print):
            raise rf.ReplayFilmError("no attach")
        shot = _shot(ai_target_focus={"killer": 0.7, "victim": 0.3},
                     ai_target_focus_fallback="raise")
        with mock.patch.object(rf, "sample_trajectory", fail):
            with self.assertRaises(rf.ReplayFilmError):
                rf._build_kill_context(shot, lambda m: None)

    def test_event_position_preferred(self):
        shot = _shot()
        shot["events"][0]["position"] = {"x": 5000, "y": 6000}
        def fail(name, s, e, progress=print):
            raise rf.ReplayFilmError("no attach")
        with mock.patch.object(rf, "sample_trajectory", fail):
            ctx = rf._build_kill_context(shot, lambda m: None)
        self.assertEqual(ctx["target_source"], "event_position")
        self.assertEqual(ctx["target"], (5000.0, 0.0, 6000.0))

    def test_focus_weights_missing_raises_and_clamp(self):
        with self.assertRaises(rf.ReplayFilmError):
            rf._target_focus_weights({})
        kw, vw = rf._target_focus_weights(
            {"ai_target_focus": {"killer": 2, "victim": 1}})
        self.assertAlmostEqual(kw + vw, 1.0)
        self.assertAlmostEqual(kw, 2 / 3)


if __name__ == "__main__":
    unittest.main()
