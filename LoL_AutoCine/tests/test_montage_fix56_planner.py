"""fix56 P1 camera / P2 beat / P4 contrast (0153 harsh review).

New tests only.  Covers: kill push-in envelope + quiet approach,
occlusion floor / pitch / FOV / focus / spring records, camera
state machine, occupancy solver, double-tempo judgement, cut
snap, time-warp snap record, measured kill_hit_diff, shot
strength discrimination, tier contrast + slow rationing,
self-scorer + bounded regeneration, shot-length density.
"""
import unittest

import numpy as np

from montage_studio.auto_judgment import build_auto_judgment
from montage_studio.music import analyze_pcm
from montage_studio.planner import (
    FPS, Impact, Sync, build_time_warp_snap,
    estimate_subject_height_pct, evaluate_plan_quality, make_plan,
    regenerate_plan_bounded, resolve_octave_tempo,
    shot_strength, snap_frame_to_grid,
    solve_distance_for_occupancy, target_shot_seconds)


def _plan(energy=0.9, bpm_beats=None):
    sync = Sync(0, 0, 600, 600)
    events = [Impact(str(i + 1), 100 + i * 37, 6000 + i * 37 * 60,
                     "kill", victim="V") for i in range(4)]
    beats = bpm_beats or [i * 0.6 + 0.011 for i in range(60)]
    downs = [i * 2.4 + 0.011 for i in range(15)]
    return make_plan(events, sync, 36000, beats, 3600,
                     downbeat_times=downs,
                     energy_at=lambda t: energy)


class CameraTests(unittest.TestCase):
    def test_kill_push_in_uses_full_envelope(self):
        plan = _plan()
        for shot in plan["shots"]:
            cam = shot["camera"]
            self.assertGreaterEqual(cam["kill_zoom"], 7.0)  # fix58 cap 8
            self.assertLessEqual(cam["kill_fov_delta"], -3.5)  # fix58 cap -4
            keys = cam["scene_keyframes"]
            for k in keys:
                self.assertLessEqual(abs(k["zoom"]), 12)
                self.assertLessEqual(abs(k["fov"]), 7)
                self.assertLessEqual(abs(k["yaw"]), 45)
            for a, b in zip(keys, keys[1:]):
                dt = b["time"] - a["time"]
                self.assertLessEqual(abs(b["zoom"] - a["zoom"]) / dt, 40)
                self.assertLessEqual(abs(b["fov"] - a["fov"]) / dt, 25)
                self.assertLessEqual(abs(b["yaw"] - a["yaw"]) / dt, 90)
        finale = plan["shots"][-1]["camera"]
        self.assertEqual(finale["kill_zoom"], 8.0)
        self.assertEqual(finale["kill_fov_delta"], -4.0)

    def test_quiet_approach_then_accelerate(self):
        cam = _plan()["shots"][0]["camera"]
        keys = cam["scene_keyframes"]
        zooms = [k["zoom"] for k in keys]
        self.assertLess(zooms[0], zooms[1])
        self.assertLess(zooms[1], zooms[2])
        # Second half of the push is larger than the first.
        self.assertGreater(zooms[2] - zooms[1], zooms[1] - zooms[0])
        self.assertEqual(cam["approach"], "quiet_then_accelerate")
        self.assertEqual(cam["kill_zoom_in_ms"], [120, 220])

    def test_camera_design_records(self):
        cam = _plan()["shots"][0]["camera"]
        self.assertEqual(cam["subject_height_target_pct"], [25.0, 35.0])
        floor = cam["occlusion_elevation_floor_deg"]
        self.assertEqual(floor["intro"], 50.0)
        self.assertGreater(floor["intro"], floor["kill"])
        self.assertTrue(cam["explicit_low_angle_respected"])
        self.assertTrue(22 <= cam["pitch_target_deg"]["kill"] <= 30)
        self.assertTrue(38 <= cam["fov_target_deg"]["kill"] <= 48)
        self.assertEqual(cam["focus_weights"],
                         {"hero": 0.65, "victim": 0.35})
        self.assertTrue(0.85 <= cam["spring_damping_zeta"] <= 1.0)
        self.assertEqual(cam["tracking_error_target_pct"], 5.0)
        states = [s["state"] for s in cam["state_machine"]]
        self.assertEqual(states, ["WIDE", "TRACK", "ACTION",
                                  "IMPACT", "CONFIRM", "EXIT"])
        for s in cam["state_machine"]:
            self.assertLessEqual(s["start_s"], s["end_s"])

    def test_occupancy_solver_round_trip(self):
        dist = solve_distance_for_occupancy(30.0, 44.0)
        self.assertAlmostEqual(
            estimate_subject_height_pct(dist, 44.0), 30.0, delta=0.1)
        occ = _plan()["shots"][0]["camera"]["occupancy_estimate"]
        self.assertEqual(occ["kill_target_pct"], [25.0, 35.0])
        self.assertEqual(occ["wide_target_pct"], [12.0, 18.0])
        self.assertLess(occ["kill_distance_units"],
                        occ["wide_distance_units"])


class BeatTests(unittest.TestCase):
    def test_double_tempo_halved_0153_shape(self):
        beats = [i * 0.3 + 0.013 for i in range(80)]
        downs = [0.013, 2.393, 4.753, 7.093, 8.273, 9.453, 11.813]
        rec = resolve_octave_tempo(beats, downs)
        self.assertTrue(rec["halved"])
        self.assertAlmostEqual(rec["chosen_bpm"], 100.0, delta=1.0)

    def test_genuine_fast_tempo_kept(self):
        beats = [i / 3 for i in range(60)]          # 180 BPM
        downs = [i * 4 / 3 for i in range(10)]      # 4 beats/bar
        rec = resolve_octave_tempo(beats, downs)
        self.assertFalse(rec["halved"])
        self.assertAlmostEqual(rec["chosen_bpm"], 180.0, delta=1.0)

    def test_no_evidence_no_halving(self):
        rec = resolve_octave_tempo([i * 0.3 for i in range(40)])
        self.assertFalse(rec["halved"])

    def test_weak_offbeats_halve_by_strength(self):
        beats = [i * 0.3 for i in range(40)]
        strengths = [1.0 if i % 2 == 0 else 0.3 for i in range(40)]
        rec = resolve_octave_tempo(beats, (), strengths)
        self.assertTrue(rec["halved"])
        strong = [1.0] * 40
        rec2 = resolve_octave_tempo(beats, (), strong)
        self.assertFalse(rec2["halved"])

    def test_plan_applies_halving_and_records(self):
        beats = [i * 0.3 + 0.013 for i in range(120)]
        downs = [0.013 + i * 2.4 for i in range(15)]
        plan = _plan(bpm_beats=beats)
        # _plan passes its own downbeats; rebuild explicitly:
        sync = Sync(0, 0, 600, 600)
        events = [Impact(str(i + 1), 100 + i * 37,
                         6000 + i * 37 * 60, "kill", victim="V")
                  for i in range(4)]
        plan = make_plan(events, sync, 36000, beats, 3600,
                         downbeat_times=downs,
                         energy_at=lambda t: 0.9)
        octave = plan["beat_alignment"]["octave_tempo"]
        self.assertTrue(octave["halved"])
        self.assertAlmostEqual(octave["chosen_bpm"], 100.0, delta=1.0)
        gaps = [b - a for a, b in zip(plan["beat_frames"],
                                      plan["beat_frames"][1:])]
        self.assertAlmostEqual(sorted(gaps)[len(gaps) // 2], 36,
                               delta=2)

    def test_kill_hit_diff_measured_not_quantised(self):
        plan = _plan()
        rows = plan["beat_alignment"]["kill_hit_diff_ms"]
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["basis"],
                             "measured_float_beat_time")
            self.assertNotEqual(row["diff_ms"], -16.7)
            self.assertTrue(row["within_16_6ms"])

    def test_snap_frame_to_grid_respects_constraints(self):
        frame, shift = snap_frame_to_grid(100, [90, 120], 95, 130, 30)
        self.assertEqual((frame, shift), (120, 20))
        frame, shift = snap_frame_to_grid(100, [90], 95, 130, 30)
        self.assertEqual((frame, shift), (100, 0))

    def test_time_warp_snap_record(self):
        # Anchor 10 frames before a strong beat: warp stretches
        # the pre-kill 1.5s, IN/OUT unchanged.
        rec = build_time_warp_snap(200, 60, 300, [210], [180, 216])
        self.assertTrue(rec["within_tolerance"])
        self.assertEqual(rec["target_frame"], 210)
        self.assertTrue(0.85 <= rec["speed"] <= 1.35)
        total_out = sum(s["output_end_s"] - s["output_start_s"]
                        for s in rec["segments"])
        self.assertAlmostEqual(total_out, (300 - 60) / FPS,
                               delta=0.02)
        warp = [s for s in rec["segments"]
                if s["kind"] == "pre_kill_warp"][0]
        self.assertAlmostEqual(
            warp["source_end_s"] - warp["source_start_s"], 1.5,
            delta=0.02)
        # Preferred +-12% band is recorded; expansion flagged.
        self.assertEqual(rec["speed_range_preferred"], [0.88, 1.12])

    def test_cuts_on_beat_grid_and_first_last_kill(self):
        plan = _plan()
        beats = set(plan["beat_frames"])
        for shot in plan["shots"]:
            self.assertIn(shot["anchor_output"], beats)
        self.assertLessEqual(plan["shots"][0]["anchor_output"],
                             int(1.5 * FPS))
        last = plan["shots"][-1]
        self.assertGreaterEqual(
            last["output_end"] - last["anchor_output"], FPS)


class ContrastTests(unittest.TestCase):
    def test_strength_discriminates_single_kills(self):
        values = [shot_strength(["kill"], [100 + i * 37], index=i,
                                total=4, is_finale=i == 3,
                                prev_kill_time=(100 + (i - 1) * 37
                                                if i else None))
                  for i in range(4)]
        self.assertEqual(len(set(values)), 4)
        self.assertEqual(max(values), values[-1])
        plan = _plan()
        strengths = [s["strength"] for s in plan["shots"]]
        self.assertEqual(len(set(strengths)), 4)
        wave = plan["beat_alignment"]["wave_order"]
        self.assertEqual(wave["strengths"], strengths)

    def test_tiers_contrast_and_slow_rationed(self):
        plan = _plan()
        plan["music_analysis"] = {"bpm": 200.0}
        plan["climax_analysis"] = {"energy": [0.9] * 40}
        judgment = build_auto_judgment(plan)
        tiers = [r["tier"] for r in judgment["shots"]]
        self.assertGreater(len(set(tiers)), 1)
        self.assertEqual(tiers[-1], "hot")
        self.assertLessEqual(tiers.count("hot"), 2)
        # Octave-corrected BPM reaches the judgment.
        self.assertAlmostEqual(judgment["shots"][0]["bpm"], 100.0,
                               delta=2.0)
        self.assertEqual(judgment["shots"][0]["bpm_raw"], 200.0)
        slow = sum(1 for r in judgment["shots"]
                   if r["slow_judgment"]["applied"])
        self.assertLessEqual(slow, 1)
        scores = [r["score"] for r in judgment["shots"]]
        self.assertEqual(max(scores), scores[-1])

    def test_shot_length_density(self):
        # fix63 standard single-kill shot: about 2.4-3.0s
        # (pre 1.5 + post 1.2, varied by energy/index cycle).
        for index in range(8):
            for energy in (0.0, 0.5, 1.0):
                value = target_shot_seconds(["kill"], energy, index)
                self.assertTrue(2.4 <= value <= 3.0, value)
        self.assertGreater(
            target_shot_seconds(["kill", "kill"], 0.5, 1),
            target_shot_seconds(["kill"], 0.5, 1))


class QualityTests(unittest.TestCase):
    def test_self_scorer_pass_and_fail(self):
        plan = _plan()
        quality = plan["quality"]
        self.assertIn("score_10", quality)
        self.assertTrue(quality["metrics"]
                        ["occupancy_estimate_recorded"])
        self.assertTrue(quality["passed"], quality["failures"])
        broken = dict(plan)
        broken["shots"] = [dict(s, strength=2.01)
                           for s in plan["shots"]]
        bad = evaluate_plan_quality(broken)
        self.assertFalse(bad["passed"])
        self.assertTrue(bad["next_adjustments"])

    def test_bounded_regeneration_max_three(self):
        calls = []

        def make(attempt, adjustments):
            calls.append(attempt)
            plan = _plan()
            if attempt < 3:
                plan["quality"] = {
                    "score_10": 5.0, "passed": False,
                    "failures": ["x"],
                    "next_adjustments": ["直す"]}
            return plan

        best = regenerate_plan_bounded(make, max_attempts=99)
        self.assertEqual(calls, [1, 2, 3])
        history = best["quality"]["regeneration"]["attempts"]
        self.assertEqual(len(history), 3)

    def test_music_octave_by_onset_strength(self):
        rate = 11025
        y = np.zeros(rate * 12, dtype=np.float32)
        # True 100 BPM strong beats + weak eighth off-beats.
        for i in range(20):
            t = 0.5 + i * 0.6
            y[int(t * rate):int(t * rate) + 1500] = 0.9
            t2 = t + 0.3
            y[int(t2 * rate):int(t2 * rate) + 1500] = 0.25
        analysis = analyze_pcm(y, rate)
        self.assertLess(analysis.bpm, 140)


if __name__ == "__main__":
    unittest.main()
