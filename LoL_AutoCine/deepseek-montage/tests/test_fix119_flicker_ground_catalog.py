"""fix119: camera kinematics/LPF, absolute-Y ground clamp,
expanded technique catalog + system diversity gates.

montage_15: FLICKER p95=0.0532, 28/50 jumps in shot-004
(no pulse effects), foreground terrain in low_hero endings
9/13, kill effects bright-family only.
"""
import math
import unittest

from montage_studio import ai_director as ad
from montage_studio import camera_presets as cp
from montage_studio import replay_film as rf


class KinematicsTests(unittest.TestCase):
    def test_velocity_and_accel_capped(self):
        times = [i * 0.05 for i in range(41)]
        # 10deg/s yaw ramp + jitter: must be capped at 2.5
        rot = [(i * 0.5 + (0.3 if i % 2 else -0.3),
                40.0, 0.0) for i in range(41)]
        out, clamped = rf._limit_kinematics(rot, times)
        self.assertGreater(clamped, 0)
        vels = [(out[i][0] - out[i - 1][0]) / 0.05
                for i in range(1, len(out))]
        self.assertLessEqual(max(abs(v) for v in vels),
                             rf.YAW_RATE_MAX + 1e-6)
        acc = [(vels[i] - vels[i - 1]) / 0.05
               for i in range(1, len(vels))]
        self.assertLessEqual(
            max(abs(a) for a in acc),
            rf.ANGULAR_ACCEL_MAX + 1e-6)

    def test_lpf_removes_jitter_keeps_count(self):
        vals = [(float(i) * 0.1 + (1.0 if i % 2 else -1.0),
                 40.0, 0.0) for i in range(41)]
        out = rf._lpf_zero_phase(vals, 0.05, 6.0)
        self.assertEqual(len(out), len(vals))
        raw = max(abs(vals[i][0] - vals[i - 1][0])
                  for i in range(1, len(vals)))
        smooth = max(abs(out[i][0] - out[i - 1][0])
                     for i in range(1, len(out)))
        self.assertLess(smooth, raw * 0.6)

    def test_build_sequence_abs_y_and_no_rounding(self):
        keys = [{"t": i * 0.05, "yaw": float(i % 5),
                 "pitch": 26.0, "dist": 1000.0}
                for i in range(81)]
        shot = {"shot_id": "shot-001", "start": 100.0,
                "end": 104.0,
                "camera": {"scene_keyframes": keys}}
        logs = []
        seq = rf.build_sequence(shot, (0.0, -500.0, 0.0),
                                progress=logs.append)
        for entry in seq["cameraPosition"]:
            self.assertGreaterEqual(entry["value"]["y"],
                                    rf.MIN_CAMERA_ABS_Y - 1e-6)
        self.assertTrue(any("abs_y_min=" in m for m in logs))
        self.assertTrue(any("kin_clamp=" in m for m in logs))


class GroundTests(unittest.TestCase):
    def test_low_pitch_moves_closer_not_farther(self):
        # pitch 26deg, dist 1350: dy=592, horiz=1213
        horiz, dy, raised = rf._clamp_min_height(
            1213.0, 592.0, pitch_deg=26.0)
        self.assertTrue(raised)
        self.assertAlmostEqual(dy, rf.MIN_CAMERA_HEIGHT)
        self.assertLess(horiz, 1213.0)  # closer, not extended

    def test_high_pitch_extends_along_ray(self):
        horiz, dy, raised = rf._clamp_min_height(
            700.0, 500.0, pitch_deg=45.0)
        self.assertTrue(raised)
        self.assertGreater(horiz, 700.0)

    def test_low_hero_end_height(self):
        _yaw, pitch, dist = cp.CAMERA_PRESETS["low_hero"][
            "offset_end"]
        dy = dist * math.sin(math.radians(pitch))
        self.assertGreaterEqual(dy, rf.MIN_CAMERA_HEIGHT)


class CatalogTests(unittest.TestCase):
    def test_catalog_expanded_and_mapped(self):
        self.assertGreaterEqual(len(ad.VALID_TECHNIQUES), 80)
        for tid in ad.VALID_TECHNIQUES:
            self.assertIn(tid, ad.TECHNIQUE_SYSTEMS, tid)
        self.assertIn("3段階", ad.TECHNIQUE_CATALOG)
        self.assertIn("lens_barrel", ad.VALID_KILL_EFFECTS)
        self.assertIn("color_invert", ad.VALID_KILL_EFFECTS)

    def _rows(self, techs, effects):
        rows = []
        for i, (t, e) in enumerate(zip(techs, effects)):
            rows.append({
                "distance_band": "close" if i % 2 else "far",
                "pitch_band": "low" if i % 2 else "high",
                "height_transition": "rising",
                "viewpoint_sequence": [f"p{i % 3}"],
                "techniques": t, "kill_effect": e})
        return rows

    def test_system_gates_fire(self):
        rows = self._rows(
            [["flash", "bloom_glow"]] * 6,
            ["flash", "bloom_burst"] * 3)
        problems = ad.diversity_problems(rows)
        self.assertTrue(any("technique_system_unique" in p
                            for p in problems))
        self.assertTrue(any("kill_effect_light_heavy" in p
                            for p in problems))

    def test_diverse_plan_passes_system_gates(self):
        rows = self._rows(
            [["push_in_cam", "fx_lens_barrel"],
             ["spd_slow_kill", "col_teal_orange"],
             ["fx_edge_pop", "tr_radial"],
             ["aud_impact_duck", "cam_crane_up"],
             ["fx_afterimage", "lut_warm"],
             ["orbit_cam", "fx_light_streak"]],
            ["lens_barrel", "edge_pop", "afterimage",
             "monochrome_flash", "flash", "radial_blur"])
        problems = ad.diversity_problems(rows)
        self.assertFalse(
            [p for p in problems
             if "technique" in p or "kill_effect" in p],
            problems)

    def test_high_risk_repeat_gate(self):
        rows = self._rows(
            [["fx_color_invert", "push_in_cam"],
             ["fx_monochrome_flash", "orbit_cam"],
             ["spd_slow_kill", "col_noir"],
             ["fx_edge_pop", "tr_cut"],
             ["aud_impact_duck", "cam_crane_up"],
             ["fx_afterimage", "lut_warm"]],
            ["color_invert", "monochrome_flash", "edge_pop",
             "afterimage", "lens_barrel", "flash"])
        self.assertIn("high_risk_technique_repeat2",
                      ad.diversity_problems(rows))


if __name__ == "__main__":
    unittest.main()
