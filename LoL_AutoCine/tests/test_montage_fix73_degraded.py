"""fix73: QA-degraded shots are kept, not truncated.

PC 2026-12-15 13:16: velocity_change x1 on shot-002, with
conventional fallback banned (fix72), truncated shots 2-5
into a 2.6s video.  Soft camera-QA violations now degrade;
duplicate/flicker take QA is judged on unique frames
(judgment only, video never time-packed); degraded shots
get weaker presentation.  Hard framing violations and the
external-fallback ban are unchanged.
"""
import unittest
from unittest import mock

from montage_studio import live_capture
from montage_studio.auto_judgment import weaken_degraded_styles
from montage_studio.camera_diagnostics import duplicate_gate_verdict
from montage_studio.camera_solver import camera_qa_gate
from montage_studio.planner import PlanError


def row(**kw):
    base = {"time": 0.0, "pitch_deg": 40.0, "occupancy": 0.10,
            "centre_offset": 0.1, "kill_weight": 0.0,
            "aa_weight": 0.0, "velocity_change": 0.0,
            "angular_velocity_deg_s": 0.0}
    base.update(kw)
    return base


class CameraGateSeverityTests(unittest.TestCase):
    def test_velocity_change_single_is_soft_degraded(self):
        gate = camera_qa_gate([row(velocity_change=250.0)])
        self.assertFalse(gate["passed"])
        self.assertTrue(gate["degraded"])
        self.assertEqual(gate["hard_violation_count"], 0)
        self.assertEqual(gate["soft_violation_count"], 1)

    def test_velocity_change_extreme_is_hard(self):
        gate = camera_qa_gate([row(velocity_change=900.0)])
        self.assertFalse(gate["degraded"])
        self.assertEqual(gate["hard_violation_count"], 1)

    def test_framing_violation_is_hard(self):
        gate = camera_qa_gate([row(pitch_deg=10.0)])
        self.assertEqual(gate["hard_violation_count"], 1)
        self.assertFalse(gate["degraded"])


class RaiseHelperTests(unittest.TestCase):
    def diag(self, violations, hard):
        return {"qa_failed": True, "qa_attempts": 5,
                "qa_gate": {"passed": False,
                            "violation_count": len(violations),
                            "hard_violation_count": hard,
                            "soft_violation_count":
                                len(violations) - (hard or 0),
                            "violations": violations,
                            "keys_checked": 20,
                            "dark_ratio": None}}

    def test_soft_only_returns_degraded_not_raise(self):
        out = live_capture._raise_if_camera_qa_failed(
            self.diag([{"check": "velocity_change",
                        "severity": "soft"}], 0), "shot-002")
        self.assertTrue(out["degraded"])
        self.assertIn("弱い演出", out["reason"])

    def test_hard_still_raises(self):
        with self.assertRaises(PlanError):
            live_capture._raise_if_camera_qa_failed(
                self.diag([{"check": "pitch",
                            "severity": "hard"}], 1), "shot-002")

    def test_legacy_diag_without_severity_is_hard(self):
        diag = self.diag([{"check": "occupancy"}], None)
        diag["qa_gate"].pop("hard_violation_count")
        with self.assertRaises(PlanError):
            live_capture._raise_if_camera_qa_failed(diag, "shot-001")


class DedupGateTests(unittest.TestCase):
    def test_19pct_duplicate_accepted_degraded(self):
        dedup = {"unique_frames": 810, "effective_fps": 48.6,
                 "removed_ratio": 0.19}
        gate = duplicate_gate_verdict(0.19, strict=True,
                                      dedup=dedup)
        self.assertEqual(gate["verdict"],
                         "dedup_accepted_with_warning")

    def test_below_30_unique_fps_rejects(self):
        dedup = {"unique_frames": 300, "effective_fps": 18.0}
        gate = duplicate_gate_verdict(0.70, strict=True,
                                      dedup=dedup)
        self.assertEqual(gate["verdict"], "reject")

    def test_without_dedup_old_behaviour(self):
        self.assertEqual(
            duplicate_gate_verdict(0.19, strict=True)["verdict"],
            "reject")


class TakeQaDegradedTests(unittest.TestCase):
    def run_qa(self, qa):
        with mock.patch(
                "montage_studio.camera_diagnostics.measure_take_qa",
                return_value=qa):
            return live_capture._qa_and_repair_take(
                "raw.mp4", "ffmpeg", 0, 100, [50],
                lambda *_: None, "ゲーム側録画", strict=True)

    def qa(self, dup=0.19, unique_eff=39.0, flicker=False,
           unique_flicker=False):
        return {
            "duplicate_qa": {"duplicate_ratio": dup,
                             "effective_fps": 39.0,
                             "duplicate_longest_run": 2},
            "dark_qa": {"buried_dark": False},
            "flicker_qa": {"flicker": flicker,
                           "diff1_median": 9.0 if flicker else 1.0,
                           "diff1_median_max": 6.0,
                           "jump_frame_count": 0,
                           "jump_frame_ratio": 0.0,
                           "jump_ratio_max": 0.02},
            "glitch_qa": {"detected_count": 0,
                          "glitch_frame_indices": [],
                          "window_start_frame": 0,
                          "repairable": True},
            "dedup_qa": {"unique_frames": 81,
                         "effective_fps": unique_eff,
                         "flicker_unique":
                             {"flicker": unique_flicker}},
            "qa_measure_seconds": 0.1}

    def test_duplicate_judged_after_removal_kept(self):
        out = self.run_qa(self.qa())
        self.assertTrue(out["degraded"])

    def test_flicker_unique_pass_kept_degraded(self):
        out = self.run_qa(self.qa(flicker=True))
        self.assertTrue(out["degraded"])
        self.assertTrue(out["flicker_qa"]["dedup_accepted"])

    def test_flicker_unique_fail_still_rejects(self):
        with self.assertRaises(PlanError):
            self.run_qa(self.qa(flicker=True,
                                unique_flicker=True))


class WeakenStylesTests(unittest.TestCase):
    def test_degraded_shot_effects_weakened(self):
        styles = {
            "shot-001": {"style": "clean", "grade": 0.3,
                         "accent": 0.0,
                         "effects": {"spin_motion": 0.5,
                                     "glint": 0.4}},
            "shot-002": {"style": "clean", "grade": 0.3,
                         "accent": 0.0,
                         "effects": {"spin_motion": 0.5}}}
        captures = {
            "shot-001": {"qa": {"sequence_camera": {
                "camera_qa_degraded": {"degraded": True}}}},
            "shot-002": {"qa": {}}}
        out, weakened = weaken_degraded_styles(styles, captures)
        self.assertEqual(weakened, ["shot-001"])
        self.assertNotIn("spin_motion", out["shot-001"]["effects"])
        self.assertIn("glint", out["shot-001"]["effects"])
        self.assertIs(out["shot-002"], styles["shot-002"])


if __name__ == "__main__":
    unittest.main()
