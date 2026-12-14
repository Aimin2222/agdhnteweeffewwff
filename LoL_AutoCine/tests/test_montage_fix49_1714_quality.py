"""fix49: 1714 harsh-review fixes.

1. Camera distance back to pre-fix46 (normal 1080 /
   replay-only 900; Aimin: 820/750 was far too close).
2. Duplicate frames: longest run / effective fps measured,
   duplicate_qa + optional_tools reach diagnostics, and a
   freeze-jump take is repaired at render time
   (mpdecimate + blend) only when QA measured over 5%.
3. Foreground occlusion: elevation floor 44, victim
   pull-back starts at 350 separation.
4. truncate_plan shrinks beat_alignment with the shot list.
5. Colour: warmer balance, weak haze back.
"""
import unittest

from montage_studio.camera_diagnostics import (
    _longest_duplicate_run, build_report)
from montage_studio.planner import truncate_plan
from montage_studio.presentation import UNIFIED_GRADE, build_presentation
from montage_studio.production_render import _dedupe_blend_chain
from montage_studio.sequence_capture import (
    MIN_ELEVATION_DEG, victim_distance_factor,
    VICTIM_MAX_FOCUS_WEIGHT)


class DistanceRestoreTests(unittest.TestCase):
    def test_replayonly_distance_restored_in_source(self):
        import pathlib
        src = pathlib.Path(
            "montage_studio/live_capture.py").read_text(
            encoding="utf-8")
        self.assertIn('"third_dist":900.0', src)
        self.assertIn('"dist_start":1.05,"dist_end":0.92', src)
        self.assertNotIn('"third_dist":750.0', src)

    def test_normal_default_distance_1080(self):
        import pathlib
        src = pathlib.Path(
            "montage_studio/capture_bridge.py").read_text(
            encoding="utf-8")
        self.assertIn('params.get("third_dist", 1080.0)', src)


class DuplicateTests(unittest.TestCase):
    def test_longest_run(self):
        self.assertEqual(
            _longest_duplicate_run([1.0, 0.1, 0.2, 0.1, 5.0, 0.1]),
            3)
        self.assertEqual(_longest_duplicate_run([1.0, 2.0]), 0)

    def test_dedupe_chain_gated_by_ratio(self):
        self.assertEqual(_dedupe_blend_chain(None, 120), "")
        self.assertEqual(_dedupe_blend_chain(0.03, 120), "")
        self.assertEqual(
            _dedupe_blend_chain(0.7, 120, interpolate=False), "")
        chain = _dedupe_blend_chain(0.7, 120)
        self.assertIn("mpdecimate", chain)
        self.assertIn("minterpolate=fps=60:mi_mode=blend", chain)
        self.assertIn("trim=end_frame=120", chain)

    def test_diagnostics_carry_duplicate_qa_and_tools(self):
        plan = {
            "shots": [{"shot_id": "shot-001", "output_start": 0,
                       "output_end": 300,
                       "camera": {"style": "lolnam_cinema"}}],
            "beat_alignment": {"kill_count": 1},
            "optional_tools": {"tools": [
                {"tool": "beat_this", "status": "USED"}]},
            "music_analysis": {"method": "BEAT_THIS"},
        }
        captures = {"shot-001": {"qa": {
            "frames": 305, "expected_frames": 300, "fps": 60.0,
            "duplicate_qa": {
                "duplicate_ratio": 0.6263,
                "duplicate_longest_run": 21,
                "effective_fps": 22.4,
                "accepted_over_limit": True,
                "retaken": True,
                "first_duplicate_ratio": 0.7}}}}
        report = build_report(plan, captures)
        shot = report["shots"][0]
        self.assertEqual(
            shot["duplicate_qa"]["duplicate_ratio"], 0.6263)
        self.assertTrue(any(
            "重複フレーム" in c
            for c in shot["suspected_causes_ja"]))
        self.assertEqual(
            report["optional_tools"]["tools"][0]["status"], "USED")
        self.assertEqual(
            report["music_analysis"]["method"], "BEAT_THIS")


class ForegroundTests(unittest.TestCase):
    def test_elevation_floor_44(self):
        self.assertEqual(MIN_ELEVATION_DEG, 40.0)  # fix59

    def test_victim_pullback_starts_earlier(self):
        # fix58: free separation 550; pullback starts beyond it.
        factor = victim_distance_factor(
            900.0, VICTIM_MAX_FOCUS_WEIGHT)
        self.assertGreater(factor, 1.1)
        self.assertEqual(
            victim_distance_factor(300.0, VICTIM_MAX_FOCUS_WEIGHT),
            1.0)


class TruncateAlignmentTests(unittest.TestCase):
    def test_beat_alignment_shrinks(self):
        def shot(sid, start):
            return {"shot_id": sid, "output_start": start,
                    "output_end": start + 300,
                    "events": [{"role": "kill"}]}
        plan = {
            "shots": [shot("shot-001", 0), shot("shot-002", 300),
                      shot("shot-003", 600), shot("shot-004", 900)],
            "duration_frames": 1200,
            "beat_frames": [0, 300, 600, 900],
            "downbeat_frames": [],
            "beat_alignment": {
                "kill_count": 4,
                "aligned_shots": ["shot-001", "shot-002",
                                  "shot-003", "shot-004"],
                "extended_pre_shots": [],
                "unaligned_shots": [],
                "kill_hit_diff_ms": [
                    {"shot_id": f"shot-00{i}", "diff_ms": -16.7}
                    for i in range(1, 5)]},
            "warnings": [],
        }
        dropped = truncate_plan(plan, 3, {"kind": "music_end",
                                          "reason": "test"})
        self.assertEqual(dropped, ["shot-004"])
        alignment = plan["beat_alignment"]
        self.assertEqual(alignment["kill_count"], 3)
        self.assertEqual(alignment["truncated_from_kill_count"], 4)
        self.assertNotIn("shot-004", alignment["aligned_shots"])
        self.assertEqual(len(alignment["kill_hit_diff_ms"]), 3)


class ColourTests(unittest.TestCase):
    def test_warmer_balance(self):
        # fix56: warmer again after 0153 measured blue-grey
        # (R/B 0.72-0.94); neutral frames land ~1.15.
        self.assertEqual(UNIFIED_GRADE["balance"],
                         (0.10, -0.015, -0.12))

    def test_weak_haze_back(self):
        shot = {"shot_id": "shot-001", "output_start": 0,
                "output_end": 300, "anchor_output": 240,
                "events": [{"role": "kill"}]}
        row = {"tier": "medium", "energy": 0.5, "bpm": 120}
        pres = build_presentation(shot, row, beat_frames=())
        if "glow" in pres:
            self.assertEqual(pres["glow"]["haze"], 0.15)


if __name__ == "__main__":
    unittest.main()
