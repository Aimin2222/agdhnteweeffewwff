"""Beat-alignment fallback tests (PC test 2026-12-11).

Symptom: same-match verification passed, then production stopped with
"no complete beat-aligned event segment" even though the song was
fast.  The first usable beat landed after the normal 1.2s pre-roll
window, so every group was omitted and the output cursor never
advanced.  These tests pin the fallback tiers:

A. normal-window beat (unchanged behaviour, always preferred),
B. extended pre-roll beat (score-penalised),
C. plain-timing shot with a Japanese warning (never a total stop
   while kills and music exist).

Synthetic data only; no real player names.
"""
from __future__ import annotations

import unittest

from montage_studio.planner import FPS, Impact, PlanError, Sync, make_plan

SYNC = Sync(0.0, 10.0, 960.0, 970.0)
VIDEO_FRAMES = 970 * FPS


def impacts(times):
    return [Impact(str(i + 1), t, round((t + 10.0) * FPS), "kill")
            for i, t in enumerate(times)]


def assert_gapless(test, plan):
    shots = plan["shots"]
    test.assertEqual(shots[0]["output_start"], 0)
    for prev, cur in zip(shots, shots[1:]):
        test.assertEqual(prev["output_end"], cur["output_start"])
        test.assertLessEqual(prev["source_end"], cur["source_start"])
    for shot in shots:
        test.assertEqual(shot["output_end"] - shot["output_start"],
                         shot["source_end"] - shot["source_start"])
        test.assertLessEqual(shot["source_start"],
                             shot["events"][0]["source_frame"])
        test.assertLess(shot["events"][-1]["source_frame"],
                        shot["source_end"])
    test.assertEqual(plan["duration_frames"], shots[-1]["output_end"])


class TestBeatFallback(unittest.TestCase):
    def test_pc_symptom_first_beat_at_3s_fast_song(self):
        # Fast beat train, but detection only starts at 5.5s (past
        # the fix46 long normal pre-roll, inside extended window).
        beats = [5.5 + 0.35 * k for k in range(80)]
        plan = make_plan(impacts([250.0, 430.0, 700.0]), SYNC,
                         VIDEO_FRAMES, beats, 30 * FPS)
        self.assertEqual(len(plan["shots"]), 3)
        assert_gapless(self, plan)
        # Every kill still lands on a beat (tier B for the first).
        for shot in plan["shots"]:
            self.assertIn(shot["anchor_output"], plan["beat_frames"])
        # fix48: picture leads the hit by 1 frame.
        self.assertEqual(plan["shots"][0]["anchor_output"],
                         int(5.5 * FPS) - 1)
        align = plan["beat_alignment"]
        self.assertEqual(align["extended_pre_shots"], ["shot-001"])
        self.assertEqual(align["unaligned_shots"], [])
        self.assertEqual(align["kill_count"], 3)
        # 1 frame before the measured 5.5s hit (fix48).
        self.assertEqual(align["first_beat_seconds"],
                         round((int(5.5 * FPS) - 1) / FPS, 3))
        self.assertTrue(any("キル前の映像を長め" in w
                            for w in plan["warnings"]))

    def test_normal_window_beat_preferred_over_extension(self):
        # A beat inside the normal window must win; no extension.
        beats = [0.5 * k for k in range(60)]
        plan = make_plan(impacts([250.0, 430.0, 700.0]), SYNC,
                         VIDEO_FRAMES, beats, 30 * FPS)
        self.assertEqual(len(plan["shots"]), 3)
        assert_gapless(self, plan)
        self.assertEqual(plan["warnings"], [])
        self.assertEqual(plan["beat_alignment"]["extended_pre_shots"], [])
        self.assertEqual(plan["beat_alignment"]["unaligned_shots"], [])
        for shot in plan["shots"]:
            self.assertIn(shot["anchor_output"], plan["beat_frames"])
            pre = (shot["events"][0]["source_frame"]
                   - shot["source_start"]) / FPS
            self.assertLessEqual(pre, 3.2 + 1e-9)  # fix54 default pre-roll

    def test_unalignable_beats_fall_back_to_plain_timing(self):
        # Beats exist but far too late/sparse for any window.
        beats = [20.0 + 4.0 * k for k in range(5)]
        plan = make_plan(impacts([250.0, 430.0, 700.0]), SYNC,
                         VIDEO_FRAMES, beats, 30 * FPS)
        self.assertEqual(len(plan["shots"]), 3)
        assert_gapless(self, plan)
        align = plan["beat_alignment"]
        self.assertEqual(len(align["unaligned_shots"]), 3)
        self.assertEqual(align["unaligned_event_ids"], ["1", "2", "3"])
        # Plain timing: pre-roll follows the importance target
        # length (fix54: 3.2-6.8s tight takes), varies by shot.
        pre_rolls = [(shot["anchor_output"]
                      - shot["output_start"]) / FPS
                     for shot in plan["shots"]]
        for pre in pre_rolls:
            self.assertTrue(1.5 <= pre <= 5.5, pre)
        self.assertGreater(len(set(pre_rolls)), 1)
        warning = " ".join(plan["warnings"])
        self.assertIn("ビートに合わせられなかったキルが3件", warning)
        self.assertIn("最初のビート20.0秒", warning)
        self.assertIn("楽曲区間30.0秒", warning)

    def test_too_few_beats_still_produces_with_warning(self):
        plan = make_plan(impacts([250.0, 430.0]), SYNC,
                         VIDEO_FRAMES, [1.0], 30 * FPS)
        self.assertEqual(len(plan["shots"]), 2)
        assert_gapless(self, plan)
        self.assertTrue(any("ビートが1個だけ" in w
                            for w in plan["warnings"]))

    def test_multi_kill_group_extended_pre(self):
        # Two kills 1s apart form one group; first beat at 7.0s
        # (past the fix46 multikill normal window incl. group span,
        # extended pre-roll window).
        beats = [7.0 + 0.4 * k for k in range(60)]
        plan = make_plan(impacts([250.0, 251.0, 700.0]), SYNC,
                         VIDEO_FRAMES, beats, 30 * FPS)
        self.assertEqual(len(plan["shots"]), 2)
        assert_gapless(self, plan)
        self.assertEqual(len(plan["shots"][0]["events"]), 2)
        self.assertIn(plan["shots"][0]["anchor_output"],
                      plan["beat_frames"])
        self.assertEqual(plan["beat_alignment"]["extended_pre_shots"],
                         ["shot-001"])

    def test_kill_at_recording_start_cannot_extend(self):
        # Kill 1s into the recording: no source footage to extend
        # into, so the late first beat falls back to plain timing
        # instead of stopping.
        sync = Sync(0.0, 0.0, 960.0, 960.0)
        events = [Impact("1", 1.0, 1 * FPS, "kill"),
                  Impact("2", 400.0, 400 * FPS, "kill")]
        beats = [3.0 + 0.35 * k for k in range(80)]
        plan = make_plan(events, sync, 960 * FPS, beats, 30 * FPS)
        self.assertEqual(len(plan["shots"]), 2)
        assert_gapless(self, plan)
        self.assertGreaterEqual(plan["shots"][0]["source_start"], 0)
        self.assertEqual(plan["beat_alignment"]["unaligned_shots"],
                         ["shot-001"])
        # The second kill aligns normally after the fallback shot.
        self.assertIn(plan["shots"][1]["anchor_output"],
                      plan["beat_frames"])

    def test_music_overrun_warns_instead_of_stopping(self):
        # Short music section, no usable beats, several kills: the
        # plan exceeds the section and says so, but still produces.
        plan = make_plan(impacts([100.0, 200.0, 300.0, 400.0]), SYNC,
                         VIDEO_FRAMES, [20.0, 24.0, 28.0], 4 * FPS)
        # Plan is truncated to the music section at planning time.
        self.assertEqual(len(plan["shots"]), 1)
        assert_gapless(self, plan)
        self.assertLessEqual(plan["duration_frames"], 4 * FPS)
        self.assertTrue(any("BGMが終わります" in w
                            for w in plan["warnings"]))

    def test_no_kills_stops_with_japanese_numbers(self):
        with self.assertRaises(PlanError) as cm:
            make_plan([], SYNC, VIDEO_FRAMES,
                      [0.5 * k for k in range(60)], 30 * FPS)
        message = str(cm.exception)
        self.assertIn("キルが0件", message)
        self.assertIn("楽曲区間30.0秒", message)
        self.assertNotIn("no complete beat-aligned", message)


if __name__ == "__main__":
    unittest.main()
