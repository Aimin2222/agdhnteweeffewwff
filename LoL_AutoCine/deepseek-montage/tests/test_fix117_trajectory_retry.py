"""fix117: transient Replay API timeouts in trajectory sampling.

montage_14 (2026-12-20) died on shot-001: the first killer
trajectory read after ~8min of AI inference hit "The read
operation timed out" (2-3s HTTP timeouts, no retry), the victim
sampled fine seconds later, and AI target_focus_fallback=raise
stopped the whole montage over a hiccup.  Retrying the read is
execution-layer; the one-sided-trajectory decision stays AI's.
"""
import unittest
from unittest import mock

from montage_studio import replay_film as rf


class TrajectoryRetryTests(unittest.TestCase):
    def test_transient_timeout_retried_then_succeeds(self):
        calls = {"n": 0}

        def flaky(selection, name, start, end):
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("The read operation timed out")
            return [(10.0, (0.0, 0.0, 0.0)), (16.0, (1.0, 0.0, 1.0))]

        with mock.patch.object(rf, "_selection_candidates",
                               return_value=["Yasuo"]), \
                mock.patch.object(rf, "_sample_with_selection", flaky), \
                mock.patch.object(rf.time, "sleep", lambda s: None):
            track = rf.sample_trajectory("A", 10.0, 16.0,
                                         lambda m: None)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(track), 2)

    def test_non_transient_error_not_retried(self):
        calls = {"n": 0}

        def broken(selection, name, start, end):
            calls["n"] += 1
            raise rf.ReplayFilmError("カメラ追従を確認できませんでした")

        with mock.patch.object(rf, "_selection_candidates",
                               return_value=["Yasuo"]), \
                mock.patch.object(rf, "_sample_with_selection", broken):
            with self.assertRaises(rf.ReplayFilmError):
                rf.sample_trajectory("A", 10.0, 16.0, lambda m: None)
        self.assertEqual(calls["n"], 1)

    def test_transient_exhaustion_raises(self):
        calls = {"n": 0}

        def always_timeout(selection, name, start, end):
            calls["n"] += 1
            raise TimeoutError("The read operation timed out")

        with mock.patch.object(rf, "_selection_candidates",
                               return_value=["Yasuo"]), \
                mock.patch.object(rf, "_sample_with_selection",
                                  always_timeout), \
                mock.patch.object(rf.time, "sleep", lambda s: None):
            with self.assertRaises(rf.ReplayFilmError):
                rf.sample_trajectory("A", 10.0, 16.0, lambda m: None)
        self.assertEqual(calls["n"], 3)

    def test_empty_roster_not_cached(self):
        rf._ROSTER_CACHE = None
        try:
            with mock.patch.object(
                    rf, "_http",
                    side_effect=TimeoutError("timed out")):
                self.assertEqual(rf._live_roster(), {})
            self.assertIsNone(rf._ROSTER_CACHE)
            rows = [{"championName": "Yasuo",
                     "riotIdGameName": "A"}]
            with mock.patch.object(rf, "_http", return_value=rows):
                roster = rf._live_roster()
            self.assertEqual(roster.get("a"), "Yasuo")
        finally:
            rf._ROSTER_CACHE = None

    def test_poll_timeout_tolerated(self):
        render_state = {
            "cameraMode": "fps", "cameraAttached": True,
            "selectionName": "Yasuo",
            "selectionOffset": {"x": 0.0, "y": 0.0, "z": 0.0},
            "cameraPosition": {"x": 100.0, "y": 50.0, "z": 200.0}}
        seq = [
            {},                       # POST render (attach)
            render_state,             # GET render (attach check)
            {},                       # POST playback seek
            {"seeking": False},       # GET playback (seek wait)
            {},                       # POST playback play
            TimeoutError("timed out"),  # GET playback poll hiccup
            {"time": 10.0},           # GET playback
            render_state,             # GET render
            {"time": 16.0},           # GET playback
            render_state,             # GET render
            {},                       # POST playback pause (finally)
        ]

        def fake_http(method, path, payload=None, timeout=3.0):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(rf, "_http", fake_http), \
                mock.patch.object(rf.time, "sleep", lambda s: None):
            track = rf._sample_with_selection("Yasuo", "A", 10.0, 16.0)
        self.assertEqual(len(track), 2)
        self.assertEqual(track[0], (10.0, (100.0, 50.0, 200.0)))


class FallbackPriorityTests(unittest.TestCase):
    def _shot(self, fb):
        return {"shot_id": "shot-001", "start": 10.0, "end": 16.2,
                "anchor_time": 15.0,
                "events": [{"killer": "A", "victim": "B",
                            "time": 15.0}],
                "ai_target_focus": {"killer": 0.7, "victim": 0.3},
                "ai_target_focus_fallback": fb,
                "ai_camera_track_target": "midpoint"}

    def _ctx(self, fb, killer_ok):
        def fake(name, s, e, progress=print):
            if name == "A" and not killer_ok:
                raise rf.ReplayFilmError("killer timeout")
            return [(10.0, (0.0, 0.0, 0.0)),
                    (16.0, (600.0, 0.0, 300.0))]
        with mock.patch.object(rf, "sample_trajectory", fake):
            return rf._build_kill_context(self._shot(fb),
                                          lambda m: None)

    def test_priority_list_falls_through_to_victim(self):
        ctx = self._ctx(["killer_only", "victim_only", "raise"],
                        killer_ok=False)
        self.assertEqual(ctx["target_source"], "trajectory_victim")

    def test_priority_list_raise_first_stops(self):
        with self.assertRaises(rf.ReplayFilmError):
            self._ctx(["raise", "victim_only"], killer_ok=False)

    def test_single_value_still_valid(self):
        ctx = self._ctx("victim_only", killer_ok=False)
        self.assertEqual(ctx["target_source"], "trajectory_victim")

    def test_gate_accepts_list_rejects_bad(self):
        from montage_studio import ai_director as ad
        self.assertTrue(ad._valid_target_focus_fallback(
            ["killer_only", "raise"]))
        self.assertTrue(ad._valid_target_focus_fallback("raise"))
        self.assertFalse(ad._valid_target_focus_fallback(
            ["killer_only", "killer_only"]))
        self.assertFalse(ad._valid_target_focus_fallback([]))
        self.assertFalse(ad._valid_target_focus_fallback("bogus"))


if __name__ == "__main__":
    unittest.main()
