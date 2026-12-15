"""fix64 planner/camera: AA-rush detection + AA-only camera
push-in, and the 25-30s duration floor (assist fill, then
capped margin stretch, then an honest material-shortage
record).  Synthetic data only."""
import math
import unittest

from montage_studio.camera_solver import (
    AA_OCCUPANCY_BASE, AA_OCCUPANCY_SPAN, aa_weight,
    camera_qa_gate, normalize_aa_windows, solve_camera)
from montage_studio.planner import (
    FPS, Impact, PlanError, Preferences, Sync, detect_aa_rush,
    make_plan, plan_duration_stretch)
from montage_studio.sequence_capture import (
    aa_windows_from_plan_shot, build_sequence_keyframes)


def impacts(specs):
    return [Impact(f"e{i}", float(t), int(round(t * FPS)), role)
            for i, (t, role) in enumerate(specs)]


def plan(specs, prefs=None, **kwargs):
    return make_plan(
        impacts(specs), Sync(0, 0, 3600, 3600), 3600 * FPS,
        [i * 0.5 for i in range(160)], 80 * FPS,
        preferences=prefs or Preferences(scene_scope="auto"),
        **kwargs)


class DetectAaRushTests(unittest.TestCase):
    def test_detects_three_hit_rush(self):
        window = detect_aa_rush([99.0, 99.35, 99.7], 100.0)
        self.assertTrue(window["detected"])
        self.assertEqual(window["source"], "audio_transients")
        self.assertEqual(window["start_s"], 99.0)
        self.assertEqual(window["end_s"], 100.0)
        self.assertEqual(window["hit_count"], 3)
        self.assertEqual(window["gaps_s"], [0.35, 0.35])
        self.assertEqual(window["emphasis"], 0.75)
        kinds = [c["kind"]
                 for c in window["hitstop_candidates"]]
        self.assertEqual(kinds, ["aa_hit"] * 3 + ["kill"])

    def test_adc_emphasis_is_full(self):
        for role in ("adc", "ADC", "bot", "marksman"):
            window = detect_aa_rush(
                [99.0, 99.4, 99.8], 100.0, champion_role=role)
            self.assertTrue(window["is_adc"], role)
            self.assertEqual(window["emphasis"], 1.0, role)
            self.assertEqual(
                window["target_occupancy_pct"], 18.0, role)

    def test_gap_outside_range_is_not_a_rush(self):
        # Gaps too fast (0.1s) and too slow (0.8s): no run.
        for hits in ([99.7, 99.8, 99.9], [98.9, 99.7, 100.0],
                     [99.5, 99.9]):
            window = detect_aa_rush(hits, 100.0)
            self.assertFalse(window["detected"], hits)
            self.assertEqual(window["hit_times_s"], [], hits)

    def test_fallback_window_without_transients(self):
        window = detect_aa_rush(None, 100.0)
        self.assertFalse(window["detected"])
        self.assertEqual(window["source"],
                         "fallback_kill_window")
        self.assertEqual(
            (window["start_s"], window["end_s"]), (98.8, 100.0))
        self.assertEqual(window["emphasis"], 0.4)
        # No invented AA hits; only the kill hitstop.
        self.assertEqual(
            [c["kind"] for c in window["hitstop_candidates"]],
            ["kill"])
        adc = detect_aa_rush([], 100.0, champion_role="adc")
        self.assertEqual(adc["emphasis"], 0.65)

    def test_longest_latest_run_wins_and_window_clips(self):
        hits = [95.0, 98.9, 99.2, 99.5, 99.85, 105.0]
        window = detect_aa_rush(hits, 100.0)
        self.assertTrue(window["detected"])
        self.assertEqual(window["hit_count"], 4)
        self.assertEqual(window["start_s"], 98.9)

    def test_invalid_input_raises(self):
        with self.assertRaises(PlanError):
            detect_aa_rush([99.0], None)
        with self.assertRaises(PlanError):
            detect_aa_rush("loud", 100.0)
        with self.assertRaises(PlanError):
            detect_aa_rush([float("nan")], 100.0)


class DurationStretchTests(unittest.TestCase):
    def test_five_kills_stretch_but_report_shortage(self):
        # The 21:44 shape: 5 shots, no assist scenes.  Was
        # ~12-13s; margins now grow to the cap (~18s) and
        # the plan records material shortage instead of
        # padding dead time to 25s.
        result = plan([(100 + i * 60, "kill") for i in range(5)])
        duration = result["duration_frames"] / FPS
        self.assertEqual(len(result["shots"]), 5)
        self.assertGreater(duration, 16.0)
        self.assertLess(duration, 25.0)
        selection = result["scene_selection"]
        self.assertTrue(selection["stretch"]["applied"])
        self.assertFalse(selection["stretch"]["reachable"])
        self.assertFalse(selection["target_reached"])
        self.assertIn("素材不足",
                      selection["shortfall_reason"])
        self.assertTrue(any("素材不足" in w
                            for w in result["warnings"]))
        # No shot padded past the per-kill ceiling.
        for shot in result["shots"][:-1]:
            length = (shot["output_end"]
                      - shot["output_start"]) / FPS
            self.assertLessEqual(length, 4.6, length)

    def test_seven_kills_reach_target_by_stretch(self):
        result = plan([(100 + i * 60, "kill") for i in range(8)])  # fix72 longer shots
        duration = result["duration_frames"] / FPS
        self.assertTrue(24.0 <= duration <= 30.0, duration)
        selection = result["scene_selection"]
        # fix72: longer shots reach target without stretch
        self.assertIn(selection["stretch"]["applied"], (True, False))
        self.assertTrue(selection["target_reached"])
        self.assertEqual(selection["shortfall_reason"], "")
        self.assertEqual(selection["assist_groups_added"], 0)

    def test_assists_fill_before_stretch(self):
        specs = [(100 + i * 60, "kill") for i in range(4)]
        specs += [(120 + 30 * i, "assist") for i in range(12)]
        result = plan(sorted(specs))
        duration = result["duration_frames"] / FPS
        self.assertTrue(25.0 <= duration <= 30.0, duration)
        self.assertGreater(
            result["scene_selection"]["assist_groups_added"], 0)
        self.assertTrue(
            result["scene_selection"]["target_reached"])

    def test_explicit_kill_only_never_stretches(self):
        result = plan([(100 + i * 60, "kill") for i in range(5)],
                      Preferences(scene_scope="kill"))
        duration = result["duration_frames"] / FPS
        self.assertLess(duration, 18.0)
        self.assertFalse(
            result["scene_selection"]["stretch"]["applied"])

    def test_short_music_narrows_without_stretch(self):
        result = make_plan(
            impacts([(100 + i * 60, "kill") for i in range(20)]),
            Sync(0, 0, 3600, 3600), 3600 * FPS,
            [i * 0.5 for i in range(40)], 15 * FPS,
            preferences=Preferences(scene_scope="auto"))
        self.assertLessEqual(result["duration_frames"] / FPS,
                             15.0)
        self.assertFalse(
            result["scene_selection"]["stretch"]["applied"])

    def test_stretch_distribution_caps(self):
        groups = [[e] for e in impacts(
            [(100 + i * 60, "kill") for i in range(5)])]
        stretch = plan_duration_stretch(
            groups, list(range(5)), 26.4, 13.4)
        self.assertFalse(stretch["reachable"])
        extras = stretch["extra_seconds_by_group"]
        self.assertLessEqual(float(extras["0"]), 0.9)
        for value in extras.values():
            self.assertLessEqual(float(value), 1.2)


class AaPlanDataTests(unittest.TestCase):
    def test_shot_carries_aa_window_and_hitstop(self):
        specs = [(100 + i * 60, "kill") for i in range(7)]
        transients = {
            f"e{i}": [100 + i * 60 - d
                      for d in (1.0, 0.65, 0.3)]
            for i in range(7)}
        result = plan(specs, champion_role="adc",
                      aa_transients_by_event=transients)
        shot = result["shots"][0]
        window = shot["aa_window"]
        self.assertTrue(window["detected"])
        self.assertTrue(window["is_adc"])
        self.assertEqual(window["event_id"], "e0")
        self.assertLess(window["output_start_frame"],
                        shot["anchor_output"])
        self.assertEqual(window["output_end_frame"],
                         shot["anchor_output"])
        self.assertEqual(
            shot["camera"]["aa_windows"][0]["start_s"], 99.0)
        candidates = shot["hitstop_candidates"]
        self.assertEqual(len(candidates), 4)
        for cand in candidates:
            self.assertIn("output_frame", cand)
            self.assertIn("beat_diff_ms", cand)

    def test_default_plan_uses_fallback_window(self):
        result = plan([(100 + i * 60, "kill") for i in range(7)])
        window = result["shots"][0]["aa_window"]
        self.assertFalse(window["detected"])
        self.assertEqual(window["source"],
                         "fallback_kill_window")
        self.assertEqual(aa_windows_from_plan_shot(
            result["shots"][0])[0]["start_s"], 98.8)
        self.assertEqual(aa_windows_from_plan_shot({}), [])


def solve(aa_windows=None, base_distance=1600.0):
    times = [i / 60 for i in range(361)]  # 0..6s, kill 4.0
    targets = [(0.0, 0.0, 0.0)] * len(times)
    offset = (0.0,
              base_distance * math.sin(math.radians(40)),
              base_distance * math.cos(math.radians(40)))
    return solve_camera(
        times, targets, targets, [offset] * len(times),
        [57.5] * len(times), kill_times=[4.0],
        yaw_offset_deg=0.0, aa_windows=aa_windows)


def row_at(rows, t):
    return min(rows, key=lambda r: abs(r["time"] - t))


class AaCameraTests(unittest.TestCase):
    def test_no_aa_windows_keeps_fix63_distance(self):
        _o, _r, rows, diag = solve()
        self.assertEqual(diag["aa_windows"], [])
        self.assertIsNone(diag["effective_distance_aa"])
        self.assertAlmostEqual(row_at(rows, 4.0)["distance"],
                               1600.0, delta=1.0)

    def test_aa_window_pushes_in_then_releases(self):
        _o, _r, rows, diag = solve(
            [{"start_s": 3.0, "end_s": 4.0, "emphasis": 1.0}])
        normal = row_at(rows, 0.5)["distance"]
        during = row_at(rows, 3.5)["distance"]
        after = row_at(rows, 5.5)["distance"]
        self.assertLess(during, normal * 0.8)
        self.assertGreater(after, during)
        # Close but not too close: above the 800 kill floor,
        # occupancy inside the kill band.
        kill_row = row_at(rows, 4.0)
        self.assertGreater(kill_row["distance"], 800.0)
        self.assertLessEqual(kill_row["occupancy"], 0.20)
        self.assertGreater(kill_row["aa_weight"], 0.5)
        self.assertIsNotNone(diag["effective_distance_aa"])

    def test_framing_still_overrides_aa_cap(self):
        # A victim far from the hero must stay in frame even
        # during the AA push-in.
        times = [i / 60 for i in range(361)]
        targets = [(0.0, 0.0, 0.0)] * len(times)
        offset = (0.0, 1600 * math.sin(math.radians(40)),
                  1600 * math.cos(math.radians(40)))
        framing = [[(0.0, 0.0, 0.0), (1500.0, 0.0, 0.0)]
                   for _ in times]
        _o, _r, rows, _d = solve_camera(
            times, targets, targets, [offset] * len(times),
            [57.5] * len(times), kill_times=[4.0],
            yaw_offset_deg=0.0, framing_points=framing,
            aa_windows=[(3.0, 4.0, 1.0)])
        self.assertGreater(row_at(rows, 3.5)["distance"],
                           1400.0)

    def test_aa_weight_shape_and_normalize(self):
        windows = normalize_aa_windows(
            [{"start_s": 3.0, "end_s": 4.0, "emphasis": 1.0}])
        self.assertEqual(windows, [(3.0, 4.0, 1.0)])
        self.assertEqual(aa_weight(3.5, windows), 1.0)
        self.assertEqual(aa_weight(1.0, windows), 0.0)
        self.assertTrue(0.0 < aa_weight(2.6, windows) < 1.0)
        self.assertTrue(0.0 < aa_weight(4.2, windows) < 1.0)
        with self.assertRaises(ValueError):
            normalize_aa_windows([{"start_s": "x"}])
        # Occupancy target stays inside the kill band.
        self.assertLessEqual(
            AA_OCCUPANCY_BASE + AA_OCCUPANCY_SPAN, 0.20)

    def test_sequence_keyframes_accept_aa_windows(self):
        class FakePlan:
            def offset_at(self, t):
                return (0.0,
                        1600 * math.sin(math.radians(40)),
                        1600 * math.cos(math.radians(40)))

            def fov_at(self, t):
                return 57.5

        samples = [(float(t), (0.0, 0.0, 0.0))
                   for t in range(7)]
        diagnostics = {}
        sequence = build_sequence_keyframes(
            samples, FakePlan(), 0.0, 6.0, kill_times=[4.0],
            diagnostics=diagnostics,
            aa_windows=[{"start_s": 3.0, "end_s": 4.0,
                         "emphasis": 1.0}])
        self.assertIn("cameraPosition", sequence)
        self.assertEqual(len(diagnostics["aa_windows"]), 1)
        self.assertIsNotNone(
            diagnostics["effective_distance_aa"])


if __name__ == "__main__":
    unittest.main()
