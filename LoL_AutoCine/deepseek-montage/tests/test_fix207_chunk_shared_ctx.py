"""fix207: chunked filming shares one kill context.

montage_49 attempt4 shot-003 (14.3s, 3 chunks): chunk3 start
1087.533 > victim window end kill+2.5=1083.937, so per-chunk
_build_kill_context inverted the victim sampling window, victim
0 points on every retry, AI fallback=raise aborted generation.
Chunks 1-2 filmed OK each attempt; retry never succeeded.
"""
import copy
import unittest

from montage_studio import replay_film as rf

KILL = 1081.437
START, END = 1077.985, 1092.307  # attempt4 shot-003 segment


def _shot():
    return {
        "shot_id": "shot-003", "start": START, "end": END,
        "events": [{"killer": "K", "victim": "V", "time": KILL}],
        "ai_target_focus": {"killer": 0.7, "victim": 0.3},
        "ai_target_focus_fallback": "raise",
        "ai_camera_track_target": "protagonist",
    }


class TestFix207(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._orig = rf.sample_trajectory
        rf._TRAJ_WARMED[0] = True  # no warm-up HTTP in tests

        def fake(name, start, end, progress=print, side="other",
                 replay_id=""):
            self.calls.append((name, start, end, side))
            if end <= start:
                raise rf.ReplayFilmError(
                    f"軌道サンプリング区間が不正です: {start}..{end}")
            n = max(2, int((end - start) * 4))
            return [(start + (end - start) * i / (n - 1),
                     (1000.0 + i, 50.0, 2000.0 + i))
                    for i in range(n)]

        rf.sample_trajectory = fake

    def tearDown(self):
        rf.sample_trajectory = self._orig

    def test_original_segment_ctx_ok(self):
        ctx = rf._build_kill_context(_shot(), progress=lambda s: None)
        self.assertEqual(ctx["target_source"], "trajectory_two_shot")
        victim_calls = [c for c in self.calls if c[3] == "victim"]
        self.assertEqual(victim_calls[0][1:3], (START, KILL + 2.5))

    def test_chunk3_without_shared_ctx_inverts(self):
        # documents the attempt4 bug (old per-chunk rebuild)
        cshot = _shot()
        cshot["start"], cshot["end"] = 1087.533, END
        with self.assertRaises(rf.ReplayFilmError):
            rf._build_kill_context(cshot, progress=lambda s: None)

    def test_chunk3_with_shared_ctx_no_resample(self):
        shot = _shot()
        ctx = rf._build_kill_context(shot, progress=lambda s: None)
        calls_after_ctx = len(self.calls)
        cshot = copy.deepcopy(shot)
        cshot["start"], cshot["end"] = 1087.533, END
        cshot["_kill_context_cache"] = {
            "start": 1087.533, "end": END, "ctx": ctx}
        got = rf._build_kill_context(cshot, progress=lambda s: None)
        self.assertIs(got, ctx)
        self.assertEqual(len(self.calls), calls_after_ctx)

    def test_wrapper_deterministic_window_no_retry(self):
        rf.sample_trajectory = self._orig
        calls = {"n": 0}
        orig_once = rf._sample_trajectory_once

        def counting(*a, **k):
            calls["n"] += 1
            return [(0.0, (1.0, 2.0, 3.0)), (1.0, (4.0, 5.0, 6.0))]

        rf._sample_trajectory_once = counting
        try:
            with self.assertRaises(rf.ReplayFilmError):
                rf.sample_trajectory("V", 1087.533, KILL + 2.5,
                                     progress=lambda s: None,
                                     side="victim")
            self.assertEqual(calls["n"], 0)
        finally:
            rf._sample_trajectory_once = orig_once


if __name__ == "__main__":
    unittest.main()
