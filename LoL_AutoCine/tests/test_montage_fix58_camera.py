"""fix58 camera smoothing, updated for the fix60 solver rewrite.

fix58's composite distance limiter (limit_effective_distances,
start/kill ratio cap) was deleted in fix60; the spherical
solver (camera_solver.solve_camera) now smooths log-distance
with a rate cap and clamps occupancy instead.  These tests keep
the original intent -- no sudden zoom jump, kill framing in
band, diagnostics present -- against the solver.
"""
import math
import unittest

from core.camera import (DESCENT_START_DIST_FACTOR,
                         DESCENT_START_ELEVATION,
                         FIXED_AUTO_FOV_BONUS, descent_dist_factor,
                         descent_elevation)
from montage_studio import sequence_capture as sc
from montage_studio.camera_solver import (
    DIST_LOG_RATE_MAX, kill_weight, solve_camera)


def _max_log_rate(times, dist):
    return max(abs(math.log(dist[i] / dist[i - 1]))
               / (times[i] - times[i - 1])
               for i in range(1, len(times)))


def _solve_distances(dists, kill_times):
    """Desired distances (elev 45, FOV 60) through the solver."""
    times = [i / 30 for i in range(len(dists))]
    targets = [(0.0, 0.0, 0.0)] * len(dists)
    offsets = [(0.0, d * math.sin(math.radians(45.0)),
                -d * math.cos(math.radians(45.0)))
               for d in dists]
    _o, _r, rows, _diag = solve_camera(
        times, targets, targets, offsets, [60.0] * len(dists),
        kill_times=kill_times, min_pitch_deg=40.0)
    return times, [row["distance"] for row in rows], rows


class LimiterTest(unittest.TestCase):
    def test_sudden_zoom_jump_is_rate_limited(self):
        # -42% step at t=2.0 (the 1013 jump).
        dist = [1650.0 if i / 30 < 2.0 else 957.0
                for i in range(121)]
        times, limited, rows = _solve_distances(dist, [3.0])
        # Hard band/floor is re-applied after the rate cap
        # (framing/floor wins by design), so the band-top
        # transition may exceed DIST_LOG_RATE_MAX; it must
        # still be a bounded ramp, never a jump.
        self.assertLessEqual(_max_log_rate(times, limited), 0.60)
        # fix63 kill framing: occupancy band 12-20% and the
        # 800 kill distance floor (the old 25% ceiling /
        # sub-700 kill distance was the too-close framing).
        self.assertGreaterEqual(limited[90], 800.0)
        self.assertTrue(0.12 <= rows[90]["occupancy"] <= 0.20,
                        rows[90])
        self.assertLess(limited[0], 1650.0)

    def test_steep_curve_rate_capped_kill_in_band(self):
        # fix60: start/kill ratio cap deleted; occupancy band
        # + log-rate cap replace it.
        dist = [1600.0 - 175.0 * (i / 30) for i in range(121)]
        times, limited, rows = _solve_distances(dist, [4.0])
        self.assertLessEqual(_max_log_rate(times, limited),
                             DIST_LOG_RATE_MAX + 0.01)
        # fix63 kill occupancy band is 12-20%.
        self.assertTrue(0.12 <= rows[-1]["occupancy"] <= 0.20,
                        rows[-1])

    def test_gentle_curve_start_unchanged(self):
        dist = [1000.0 * math.exp(-0.05 * (i / 30))
                for i in range(121)]
        times, limited, _rows = _solve_distances(dist, [4.0])
        # fix63: desired 1000 at FOV60 is 15.6% occupancy,
        # above the normal band top (14%), so the start is
        # pushed to the band-top distance ~1114, then the
        # gentle curve is followed without a jump.
        self.assertAlmostEqual(limited[0], 1113.5, delta=10.0)
        self.assertLessEqual(_max_log_rate(times, limited),
                             0.60)  # hard band wins over rate cap

    def test_diagnostics_keys(self):
        samples = [(float(i), (0.0, 0.0, 0.0)) for i in range(5)]
        diag = {}
        sc.build_sequence_keyframes(
            samples, _Plan(), 0.0, 4.0, kill_times=[3.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        for key in ("effective_distance_start",
                    "effective_distance_kill",
                    "effective_distance_min",
                    "effective_occupancy_min",
                    "effective_occupancy_mean",
                    "effective_occupancy_max",
                    "solver", "qa_gate", "qa_gate_csv",
                    "key_mode", "key_interval_seconds"):
            self.assertIn(key, diag)
        self.assertEqual(diag["solver"], "spherical_fix63")
        self.assertEqual(diag["key_mode"],
                         "quasi_dense_linear_fix63")
        # fix63: no segment-start anchor delay.
        self.assertNotIn("segment_start_anchor", diag)
        self.assertTrue(diag["first_key_direct_set"])


class _Plan:
    """Offset distance jumps -42% mid-shot; rotation present."""

    def offset_at(self, t):
        d = 1650.0 if t < 2.0 else 957.0
        elev = math.radians(40.0)
        return (0.0, d * math.sin(elev), -d * math.cos(elev))

    def rotation_at(self, t):
        return {"x": 0.0, "y": 40.0, "z": 0.0}

    def fov_at(self, t):
        return 60.0


class BuildKeyframesLimiterTest(unittest.TestCase):
    def test_final_keys_rate_limited_and_diagnostics(self):
        samples = [(float(i), (0.0, 0.0, 0.0)) for i in range(5)]
        diag = {}
        seq = sc.build_sequence_keyframes(
            samples, _Plan(), 0.0, 4.0, kill_times=[3.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        rows = seq["cameraPosition"]
        times = [r["time"] for r in rows]
        dist = [math.sqrt(sum(v * v for v in r["value"].values()))
                for r in rows]
        self.assertLessEqual(_max_log_rate(times, dist),
                             DIST_LOG_RATE_MAX + 0.01)
        self.assertIn("effective_distance_start", diag)
        self.assertIn("qa_gate", diag)
        # Sequence payload keys unchanged (no diagnostics leak
        # into the /replay/sequence POST body).
        self.assertEqual(set(seq), {"cameraPosition",
                                    "cameraRotation",
                                    "fieldOfView",
                                    "playbackSpeed"})

    def test_rotation_recomputed_from_smoothed_position(self):
        # fix60: plan rotation ignored entirely; rotation is
        # analytic look-at from the solved offset.
        class SidePlan(_Plan):
            def offset_at(self, t):
                return (1000.0, 800.0, 0.0)

            def rotation_at(self, t):
                return {"x": 0.0, "y": 20.0, "z": 0.0}

        samples = [(float(i), (0.0, 0.0, 0.0)) for i in range(5)]
        seq = sc.build_sequence_keyframes(
            samples, SidePlan(), 0.0, 4.0, kill_times=[3.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        rot = seq["cameraRotation"][len(seq["cameraRotation"]) // 2]
        # Aimed from +x offset: azimuth atan2(-1000, 0) = -90.
        self.assertAlmostEqual(rot["value"]["x"], -90.0, delta=2.0)


class ConstantsTest(unittest.TestCase):
    def test_descent_gentler(self):
        self.assertEqual(DESCENT_START_DIST_FACTOR, 1.15)
        self.assertEqual(DESCENT_START_ELEVATION, 44.0)
        self.assertAlmostEqual(descent_dist_factor(0.0), 1.15)
        self.assertAlmostEqual(descent_dist_factor(1.0), 1.0)
        self.assertAlmostEqual(descent_elevation(0.0, 34.0), 44.0)

    def test_victim_framing_constants(self):
        # fix60: VICTIM_DISTANCE_* / victim_distance_factor
        # deleted; framing pull-back replaces the factor.
        self.assertEqual(sc.VICTIM_MAX_FOCUS_WEIGHT, 0.35)
        self.assertAlmostEqual(sc.victim_focus_weight(0.0, 0.0),
                               0.35)
        def required(sep):
            return sc.framing_required_distance(
                (0.0, 600.0, -800.0), (sep / 2.0, 0.0, 0.0),
                [(0.0, 0.0, 0.0), (float(sep), 0.0, 0.0)], 58.0)
        self.assertLess(required(300), required(1400))

    def test_kill_push_and_elevation_floor(self):
        # fix60: KILL_PUSH_IN_* / kill_distance_factor /
        # KILL_OCCLUSION_ELEVATION_BONUS_DEG deleted.  Kill
        # push-in is the occupancy band via kill_weight
        # (ramp -1.6..-0.2 kept), pitch floor 40 + 4 at kill.
        self.assertEqual(sc.MIN_ELEVATION_DEG, 40.0)
        self.assertGreater(kill_weight(1.8, [3.0]), 0.0)
        self.assertEqual(kill_weight(3.0, [3.0]), 1.0)
        self.assertEqual(kill_weight(0.0, [3.0]), 0.0)

    def test_sequence_fov_bonus_scoped(self):
        # fix63: no FOV bonus; plan FOV is clamped to 55-60
        # and the solver sees the real FOV.
        self.assertEqual(sc.SEQUENCE_FOV_BONUS, 0.0)
        self.assertEqual(sc.SEQUENCE_FOV_MIN_DEG, 55.0)
        self.assertEqual(sc.SEQUENCE_FOV_MAX_DEG, 60.0)
        self.assertEqual(FIXED_AUTO_FOV_BONUS, 8.0)


if __name__ == "__main__":
    unittest.main()
