"""fix58 camera smoothing: composite distance limiter + constants.

PC 1013: subject ~9% of frame height at shot start (effective
distance ~1650), sudden mid-shot zoom jump (-42% in 0.5s),
subject off-centre, constant high overhead.  Root cause was
5-6 eased distance multipliers stacking with no composite
rate limiter.
"""
import math
import unittest

from core.camera import (DESCENT_START_DIST_FACTOR,
                         DESCENT_START_ELEVATION,
                         FIXED_AUTO_FOV_BONUS, descent_dist_factor,
                         descent_elevation)
from montage_studio import sequence_capture as sc


def _max_log_rate(times, dist):
    return max(abs(math.log(dist[i] / dist[i - 1]))
               / (times[i] - times[i - 1])
               for i in range(1, len(times)))


class LimiterTest(unittest.TestCase):
    def test_sudden_zoom_jump_is_rate_limited(self):
        times = [i / 30 for i in range(121)]
        # -42% step at t=2.0 (the 1013 jump).
        dist = [1650.0 if t < 2.0 else 957.0 for t in times]
        limited, diag = sc.limit_effective_distances(
            times, dist, kill_times=[3.0])
        self.assertLessEqual(_max_log_rate(times, limited),
                             sc.DISTANCE_LOG_RATE_MAX + 1e-9)
        # Kill framing preserved; start lowered instead.
        self.assertAlmostEqual(diag["effective_distance_kill"],
                               957.0, delta=2.0)
        self.assertLess(limited[0], 1650.0)

    def test_start_kill_ratio_capped_by_lowering_start(self):
        times = [i / 30 for i in range(121)]
        dist = [1600.0 - 175.0 * t for t in times]  # 1600 -> 900
        limited, diag = sc.limit_effective_distances(
            times, dist, kill_times=[4.0])
        self.assertLessEqual(diag["start_kill_distance_ratio"],
                             sc.START_KILL_DISTANCE_RATIO_MAX + 1e-9)
        self.assertAlmostEqual(limited[-1], 900.0, delta=2.0)
        self.assertLessEqual(_max_log_rate(times, limited),
                             sc.DISTANCE_LOG_RATE_MAX + 1e-9)

    def test_gentle_curve_unchanged(self):
        times = [i / 30 for i in range(121)]
        # Log rate 0.05/s and start/kill ratio e^0.2=1.22:
        # inside both limits, so the curve passes through.
        dist = [1000.0 * math.exp(-0.05 * t) for t in times]
        limited, diag = sc.limit_effective_distances(
            times, dist, kill_times=[4.0])
        for got, want in zip(limited, dist):
            self.assertAlmostEqual(got, want, delta=want * 0.01)
        self.assertEqual(diag["distance_log_rate_max"], 0.25)  # fix59

    def test_diagnostics_keys(self):
        times = [0.0, 1.0, 2.0]
        _limited, diag = sc.limit_effective_distances(
            times, [1200.0, 1000.0, 900.0], kill_times=[2.0])
        for key in ("effective_distance_start",
                    "effective_distance_kill",
                    "effective_distance_min",
                    "effective_distance_max_log_rate",
                    "start_kill_distance_ratio"):
            self.assertIn(key, diag)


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
                             sc.DISTANCE_LOG_RATE_MAX + 0.01)
        self.assertLessEqual(diag["start_kill_distance_ratio"],
                             sc.START_KILL_DISTANCE_RATIO_MAX + 0.01)
        self.assertIn("effective_distance_start", diag)
        # Sequence payload keys unchanged (no diagnostics leak
        # into the /replay/sequence POST body).
        self.assertEqual(set(seq), {"cameraPosition",
                                    "cameraRotation",
                                    "fieldOfView",
                                    "playbackSpeed"})

    def test_rotation_recomputed_from_smoothed_position(self):
        # Plan rotation is deliberately wrong (y=40 while the
        # offset elevation is 40 from +y... use x offset plan).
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
        self.assertEqual(sc.VICTIM_MAX_FOCUS_WEIGHT, 0.35)
        self.assertEqual(sc.VICTIM_DISTANCE_FREE_SEPARATION, 550.0)
        self.assertAlmostEqual(sc.VICTIM_DISTANCE_PER_UNIT,
                               1.0 / 1600.0)
        self.assertEqual(sc.VICTIM_DISTANCE_MAX_FACTOR, 1.35)
        # Separation 900 at full weight: 1 + 350/1600.
        self.assertAlmostEqual(
            sc.victim_distance_factor(900.0, 0.35),
            1.0 + 350.0 / 1600.0)
        self.assertAlmostEqual(sc.victim_focus_weight(0.0, 0.0),
                               0.35)

    def test_kill_push_and_elevation_floor(self):
        self.assertEqual(sc.KILL_PUSH_IN_FACTOR, 0.82)
        self.assertEqual(sc.KILL_PUSH_IN_RAMP, (-1.6, -0.2))
        self.assertEqual(sc.MIN_ELEVATION_DEG, 40.0)  # fix59
        self.assertEqual(sc.KILL_OCCLUSION_ELEVATION_BONUS_DEG, 4.0)  # fix59
        # Push-in already partly applied 1.2s before the kill
        # (old ramp started at -0.8).
        factor, weight = sc.kill_distance_factor(1.8, [3.0])
        self.assertGreater(weight, 0.0)
        self.assertLess(factor, 1.0)

    def test_sequence_fov_bonus_scoped(self):
        self.assertEqual(sc.SEQUENCE_FOV_BONUS, 2.0)
        self.assertEqual(FIXED_AUTO_FOV_BONUS, 8.0)


if __name__ == "__main__":
    unittest.main()
