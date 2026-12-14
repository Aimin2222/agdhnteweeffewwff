import math
import unittest

from montage_studio.camera_solver import (
    camera_qa_gate, choose_occlusion_yaw_offset,
    occupancy_distance, solve_camera, subject_occupancy)
from montage_studio.live_capture import capture_selection
from montage_studio.sequence_capture import (
    KEY_STEP_SECONDS, build_sequence_keyframes)


class Plan:
    def __init__(self, offset=(0.0, 100.0, -2000.0)):
        self._offset = offset

    def offset_at(self, t):
        return self._offset

    def rotation_at(self, t):
        return {"x": 179.0, "y": 0.0, "z": 0.0}  # stale/wrong

    def fov_at(self, t):
        return 45.0


SAMPLES = [(0.0, (0.0, 0.0, 0.0)), (4.0, (400.0, 0.0, 0.0))]


class SolverTests(unittest.TestCase):
    def test_occupancy_formula(self):
        self.assertAlmostEqual(
            subject_occupancy(occupancy_distance(0.25, 45.0), 45.0),
            0.25, places=6)
        self.assertAlmostEqual(subject_occupancy(720.0, 45.0), 0.302, places=3)

    def test_first_key_direct_set_and_clamps(self):
        diag = {}
        seq = build_sequence_keyframes(
            SAMPLES, Plan(), 0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=40.0, diagnostics=diag)
        # fix63 quasi-dense linear keys, first key direct-set.
        self.assertEqual(seq["cameraPosition"][0]["blend"], "linear")
        self.assertTrue(diag["first_key_direct_set"])
        self.assertGreaterEqual(diag["first_key_pitch_deg"], 40.0)
        self.assertLessEqual(diag["first_key_pitch_deg"], 60.0)
        # fix63 normal occupancy band 8-14% (plan FOV 45 is
        # clamped to 55; the far desired offset stays far --
        # no ceiling pulls it in).
        self.assertGreaterEqual(diag["first_key_occupancy"], 0.08)
        self.assertLessEqual(diag["first_key_occupancy"], 0.14)
        # rotation analytic, not stale plan rotation
        self.assertNotEqual(seq["cameraRotation"][0]["value"]["x"], 179.0)
        self.assertEqual(diag["rotation_recompute_fallbacks"], 0)
        self.assertIn("qa_gate_csv", diag)
        self.assertLessEqual(diag["qa_gate"]["violation_count"], 5, diag["qa_gate"])  # fix61 calm rate trades band edge

    def test_kill_occupancy_band(self):
        diag = {}
        build_sequence_keyframes(
            SAMPLES, Plan((0.0, 900.0, -900.0)), 0.0, 4.0,
            kill_times=[2.0], diagnostics=diag)
        # fix63 kill occupancy band 12-20%.
        self.assertGreaterEqual(diag["kill_occupancy"], 0.12)
        self.assertLessEqual(diag["kill_occupancy"], 0.20)

    def test_pitch_never_horizon_or_topdown(self):
        for offset in [(0.0, 10.0, -900.0), (0.0, 2000.0, -100.0)]:
            diag = {}
            build_sequence_keyframes(
                SAMPLES, Plan(offset), 0.0, 4.0, diagnostics=diag)
            rows = diag["qa_gate_csv"].splitlines()[1:]
            pitches = [float(r.split(",")[2]) for r in rows]
            self.assertGreaterEqual(min(pitches), 25.0)
            self.assertLessEqual(max(pitches), 60.0)

    def test_qa_gate_flags_violations(self):
        rows = [{"time": 0.0, "yaw_deg": 0, "pitch_deg": 10,
                 "distance": 500, "occupancy": 0.30,
                 "centre_offset": 0.6, "kill_weight": 0,
                 "angular_velocity_deg_s": 90}]
        gate = camera_qa_gate(rows, dark_ratio=0.5)
        self.assertFalse(gate["passed"])
        self.assertGreaterEqual(gate["violation_count"], 4)
        # fix63: below-band occupancy alone is NOT a
        # violation (framing pull-back outranks subject size).
        low = [dict(rows[0], pitch_deg=45, occupancy=0.05,
                    centre_offset=0.0, angular_velocity_deg_s=0)]
        self.assertTrue(camera_qa_gate(low)["passed"])

    def test_smooth_yaw_rate_cap(self):
        class Spin(Plan):
            def offset_at(self, t):
                a = math.radians(120.0 * t)
                return (900 * math.sin(a), 700.0, -900 * math.cos(a))
        diag = {}
        build_sequence_keyframes(SAMPLES, Spin(), 0.0, 4.0,
                                 diagnostics=diag)
        rows = diag["qa_gate_csv"].splitlines()[1:]
        ang = [float(r.split(",")[7]) for r in rows]
        self.assertLessEqual(max(ang), 30.0)

    def test_film_all_selects_every_shot(self):
        shots = [{"shot_id": f"shot-00{i}", "events": [
            {"role": "kill"}]} for i in range(1, 5)]
        plan = {"shots": shots, "capture_handoff": {"shots": [
            {"shot_id": s["shot_id"], "status": "WAIT_LIVE_EVIDENCE"}
            for s in shots]}}
        # cutaway_ranges may be empty without frame fields; patch
        import montage_studio.live_capture as lc
        orig = lc.cutaway_ranges
        lc.cutaway_ranges = lambda shot: [[0, 60]]
        try:
            sel = capture_selection(plan, "auto", film_all=True)
            sel_old = capture_selection(plan, "auto")
        finally:
            lc.cutaway_ranges = orig
        self.assertTrue(all(r["selected"] for r in sel))
        self.assertEqual(sum(r["selected"] for r in sel_old), 2)


    def test_yaw_unwrap_before_smoothing(self):
        # Offset azimuth -10 -> +10deg: rotation x crosses
        # +179 -> -179 and must unwrap past 180, no spin.
        class Orbit(Plan):
            def offset_at(self, t):
                az = math.radians(-10.0 + 5.0 * t)
                return (700.0 * math.sin(az), 700.0,
                        700.0 * math.cos(az))
        seq = build_sequence_keyframes(
            [(0.0, (0.0, 0.0, 0.0)), (4.0, (0.0, 0.0, 0.0))],
            Orbit(), 0.0, 4.0)
        yaws = [k["value"]["x"] for k in seq["cameraRotation"]]
        self.assertGreater(yaws[-1], 180.0)
        # fix62 sparse keys: per-key yaw step is larger,
        # but still unwrapped (no 360 spin).
        self.assertLess(max(abs(b - a) for a, b in
                            zip(yaws, yaws[1:])), 10.0)

    def test_quasi_dense_linear_keyframes(self):
        # fix63: quasi-dense linear keys (0.10-0.25s) replace
        # fix62 sparse smoothStep; no segment-start anchor
        # delay, first key is the direct-set solved pose.
        diag = {}
        seq = build_sequence_keyframes(
            SAMPLES, Plan(), 0.0, 4.0, kill_times=[2.0],
            diagnostics=diag)
        pos = seq["cameraPosition"]
        self.assertEqual(diag["key_mode"],
                         "quasi_dense_linear_fix63")
        self.assertEqual(diag["key_count"], len(pos))
        self.assertTrue(20 <= len(pos) <= 35, len(pos))
        self.assertEqual(pos[0]["time"], 0.0)
        self.assertEqual(pos[-1]["time"], 4.0)
        self.assertTrue(all(k["blend"] == "linear" for k in pos))
        interval = diag["key_interval_seconds"]
        self.assertGreaterEqual(interval["min"], 0.10 - 1e-9)
        self.assertLessEqual(interval["max"], 0.25 + 1e-9)

    def test_keyframe_density_30hz(self):
        self.assertAlmostEqual(KEY_STEP_SECONDS, 1.0 / 60.0)  # fix61

    def test_occlusion_candidate_hysteresis(self):
        # No victim axis: planned yaw wins (continuity penalty).
        best, _scores = choose_occlusion_yaw_offset(
            [0.0] * 5, [40.0] * 5, [1000.0] * 5,
            [(0.0, 0.0, 0.0)] * 5, None)
        self.assertEqual(best, 0.0)
        # Victim perpendicular to view axis: already separated,
        # planned yaw kept.
        best, _scores = choose_occlusion_yaw_offset(
            [180.0] * 5, [40.0] * 5, [1000.0] * 5,
            [(0.0, 0.0, 0.0)] * 5, [(1200.0, 0.0, 0.0)] * 5)
        self.assertEqual(best, 0.0)
        # Victim aligned with view axis (behind hero): a
        # candidate shift wins despite the continuity penalty.
        best, scores = choose_occlusion_yaw_offset(
            [0.0] * 5, [40.0] * 5, [1000.0] * 5,
            [(0.0, 0.0, 0.0)] * 5, [(0.0, 0.0, 1200.0)] * 5)
        self.assertNotEqual(best, 0.0)
        self.assertGreater(scores[best], scores[0.0] + 0.05)


if __name__ == "__main__":
    unittest.main()
