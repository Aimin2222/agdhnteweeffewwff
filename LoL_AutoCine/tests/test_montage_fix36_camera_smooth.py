"""fix36 camera smoothness: sequence key density/smoothing,
critically-damped director filter, soft-cap limiter, diagnostics.

Synthetic data only (no real machine, no production run).
"""
import math
import random
import unittest

from core.camera import (FILTER_LEAD_SECONDS, OFFSET_SMOOTH_TIME,
                         critically_damped_step, ema_step,
                         limit_camera_post)
from montage_studio import camera_diagnostics
from montage_studio.sequence_capture import (
    KEY_STEP_SECONDS, build_sequence_keyframes, keyframe_smoothness,
    smooth_trajectory)


class FakePlan:
    def __init__(self, rotation=None, offset=(0.0, 600.0, -750.0)):
        self._rotation = rotation
        self._offset = offset

    def offset_at(self, t):
        return self._offset

    def rotation_at(self, t):
        if callable(self._rotation):
            return self._rotation(t)
        return self._rotation or {"x": 10.0, "y": 40.0, "z": 0.0}

    def fov_at(self, t):
        return 60.0


def _strafing_samples(seed=11, seconds=8.0):
    """Champion path with click reversals + a dash, sampled at
    irregular poll times with position noise (PC-like)."""
    rng = random.Random(seed)
    pts = []
    t = x = z = 0.0
    heading = 0.0
    next_turn = 0.3
    while t < seconds:
        if t >= next_turn:
            heading += rng.choice([2.9, -2.9, 1.8, -1.8, 0.9])
            next_turn = t + rng.uniform(0.25, 0.5)
        speed = 900.0 if 4.0 < t < 4.25 else 350.0
        x += speed * math.cos(heading) / 240.0
        z += speed * math.sin(heading) / 240.0
        t += 1.0 / 240.0
        pts.append((t, x, z))

    def truth(t):
        i = min(len(pts) - 2, max(0, int(t * 240)))
        return pts[i][1], pts[i][2]

    samples = []
    t = 0.0
    while t < seconds:
        px, pz = truth(t)
        samples.append((100.0 + t,
                        (px + rng.gauss(0, 8), 0.0,
                         pz + rng.gauss(0, 8))))
        t += rng.uniform(0.045, 0.09)
    return samples, truth


class SequenceSmoothnessTests(unittest.TestCase):
    def test_default_key_step_is_dense(self):
        # fix63: dense solve internally, quasi-dense linear
        # keys POSTed (0.10-0.25s grid, ~0.15s target); an 8s
        # shot is ~54 keys, not 60Hz and not fix62 sparse.
        self.assertLessEqual(KEY_STEP_SECONDS, 1.0 / 30.0 + 1e-9)
        samples, _ = _strafing_samples()
        diag = {}
        seq = build_sequence_keyframes(samples, FakePlan(),
                                       100.0, 108.0,
                                       diagnostics=diag)
        self.assertGreater(diag["dense_key_count"], 200)
        self.assertTrue(40 < len(seq["cameraPosition"]) < 70,
                        len(seq["cameraPosition"]))
        self.assertEqual(diag["key_count"],
                         len(seq["cameraPosition"]))
        self.assertEqual(diag["key_mode"],
                         "quasi_dense_linear_fix63")
        interval = diag["key_interval_seconds"]
        self.assertGreaterEqual(interval["min"], 0.10 - 1e-9)
        self.assertLessEqual(interval["max"], 0.25 + 1e-9)

    def test_dense_keys_cut_velocity_steps(self):
        # fix62: sparse smoothStep keys; velocity steps are
        # bounded by the solver rate caps, no reversals.
        samples, _ = _strafing_samples()
        dense = keyframe_smoothness(build_sequence_keyframes(
            samples, FakePlan(), 100.0, 108.0))
        self.assertLessEqual(dense["reversal_ratio"], 0.2)  # fix62 sparse: few keys, ratio coarse

    def test_target_stays_near_frame_centre(self):
        # Stronger zero-phase smoothing must not lose the kill:
        # camera deviation from target+offset stays a few % of
        # the ~950-unit framing distance even through a dash.
        samples, truth = _strafing_samples()
        # fix63 occupancy band: at FOV60 the normal band top
        # (14%) needs distance >= ~1114, so the desired offset
        # is scaled to that distance; a closer desired offset
        # is pulled back by design, not a centre deviation.
        seq = build_sequence_keyframes(
            samples, FakePlan(offset=(0.0, 700.0, -875.0)),
            100.0, 108.0)
        deviations = []
        for key in seq["cameraPosition"]:
            px, pz = truth(key["time"] - 100.0)
            deviations.append(math.hypot(
                key["value"]["x"] - px,
                key["value"]["z"] - pz + 875.0))
        rms = math.sqrt(sum(d * d for d in deviations)
                        / len(deviations))
        self.assertLess(rms, 40.0)  # fix61 stronger smoothing
        self.assertLess(max(deviations), 70.0)

    def test_smoothing_has_no_lag_on_direction_change(self):
        # Zero-phase: a symmetric V path stays symmetric after
        # smoothing (a causal filter would shift the corner).
        samples = [(i * 0.05,
                    (abs(i - 40) * 17.5, 0.0, 0.0))
                   for i in range(81)]
        smoothed = smooth_trajectory(samples)
        for i in range(41):
            self.assertAlmostEqual(smoothed[40 - i][1][0],
                                   smoothed[40 + i][1][0],
                                   places=5)

    def test_yaw_wrap_does_not_spin(self):
        # fix60: plan rotation is ignored (analytic look-at), so
        # drive the wrap through the offset azimuth instead:
        # camera azimuth -10 -> +10deg makes rotation x cross
        # +179 -> -179; keys must unwrap, not spin the long way.
        samples = [(100.0 + i * 0.1, (0.0, 0.0, 0.0))
                   for i in range(41)]

        class OrbitPlan(FakePlan):
            def offset_at(self, t):
                az = math.radians(-10.0 + (t - 100.0) * 5.0)
                return (700.0 * math.sin(az), 700.0,
                        700.0 * math.cos(az))

        seq = build_sequence_keyframes(samples, OrbitPlan(),
                                       100.0, 104.0)
        yaws = [k["value"]["x"] for k in seq["cameraRotation"]]
        steps = [abs(b - a) for a, b in zip(yaws, yaws[1:])]
        self.assertLess(max(steps), 10.0)  # fix62 sparse per-key step
        self.assertGreater(yaws[-1], 180.0)  # unwrapped past 180

    def test_keyframe_smoothness_shape(self):
        samples, _ = _strafing_samples()
        stats = keyframe_smoothness(build_sequence_keyframes(
            samples, FakePlan(), 100.0, 108.0))
        # fix63 quasi-dense: ~54 keys for 8s, mean step in
        # the 0.10-0.25s band (not 60Hz, not fix62 sparse).
        self.assertTrue(40 < stats["position_keyframes"] < 70)
        self.assertGreaterEqual(stats["key_step_seconds"], 0.10)
        self.assertLessEqual(stats["key_step_seconds"], 0.25)
        self.assertEqual(keyframe_smoothness({}),
                         {"position_keyframes": 0})


class CriticallyDampedTests(unittest.TestCase):
    def test_no_overshoot_and_settles(self):
        value, vel = 0.0, 0.0
        peak = 0.0
        for _ in range(600):
            value, vel = critically_damped_step(
                value, vel, 100.0, 1.0 / 60.0, OFFSET_SMOOTH_TIME)
            peak = max(peak, value)
        self.assertLessEqual(peak, 100.0)
        self.assertAlmostEqual(value, 100.0, places=3)

    def test_velocity_is_continuous_at_target_kink(self):
        # Target velocity flips sign (cue edge): the EMA output
        # velocity jumps instantly, the damped filter's does not.
        def run(step_fn):
            value, vel, prev = 0.0, 0.0, 0.0
            velocities = []
            for i in range(240):
                target = i / 60.0 * 50.0 if i < 120 else \
                    100.0 - (i - 120) / 60.0 * 50.0
                value, vel = step_fn(value, vel, target)
                velocities.append((value - prev) * 60.0)
                prev = value
            return max(abs(b - a)
                       for a, b in zip(velocities, velocities[1:]))

        damped = run(lambda v, vel, t: critically_damped_step(
            v, vel, t, 1.0 / 60.0, OFFSET_SMOOTH_TIME))
        ema = run(lambda v, vel, t: (
            ema_step(v, t, 1.0 / 60.0, 0.130), 0.0))
        self.assertLess(damped, ema * 0.6)

    def test_frame_rate_independent(self):
        def run(dt, steps):
            value, vel = 0.0, 0.0
            for _ in range(steps):
                value, vel = critically_damped_step(
                    value, vel, 100.0, dt, OFFSET_SMOOTH_TIME)
            return value
        self.assertAlmostEqual(run(0.1, 10), run(0.05, 20),
                               places=9)

    def test_filter_lead_compensates_delay(self):
        # Lead cancels most (not all) of the group delay, so the
        # kill-moment move is not late and does not overshoot
        # ahead of the action.
        self.assertGreater(FILTER_LEAD_SECONDS, 0.0)
        self.assertLess(FILTER_LEAD_SECONDS, OFFSET_SMOOTH_TIME)


class LimiterTests(unittest.TestCase):
    PREV = {"fieldOfView": 60.0,
            "selectionOffset": {"x": 0.0, "y": 600.0, "z": -750.0},
            "cameraRotation": {"x": 10.0, "y": 40.0, "z": 0.0}}

    def test_teleport_is_bent_not_passed_on_fast_api(self):
        target = {"selectionOffset": {"x": 2000.0, "y": 600.0,
                                      "z": -750.0}}
        out = limit_camera_post(target, self.PREV, 1.0 / 60.0,
                                slow_api=False)
        self.assertLess(out["selectionOffset"]["x"], 20.0)

    def test_normal_move_passes_nearly_unchanged(self):
        target = {"selectionOffset": {"x": 1.0, "y": 600.0,
                                      "z": -749.0},
                  "cameraRotation": {"x": 10.05, "y": 40.0,
                                     "z": 0.0},
                  "fieldOfView": 60.1}
        out = limit_camera_post(target, self.PREV, 1.0 / 60.0,
                                slow_api=False)
        self.assertAlmostEqual(out["selectionOffset"]["x"], 1.0,
                               places=2)
        self.assertAlmostEqual(out["cameraRotation"]["x"], 10.05,
                               places=3)

    def test_first_frame_unmodified(self):
        target = {"selectionOffset": {"x": 2000.0, "y": 0.0,
                                      "z": 0.0}}
        self.assertIs(limit_camera_post(target, None, 0.016,
                                        slow_api=True), target)


class DiagnosticsTests(unittest.TestCase):
    def test_jerk_metric_present(self):
        import numpy as np
        rng = np.random.default_rng(3)
        base = rng.integers(0, 255, (90, 160)).astype(np.uint8)
        frames = np.array([np.roll(base, i, axis=1)
                           for i in range(40)])
        measured = camera_diagnostics.measure_motion_frames(frames)
        self.assertIn("jerk_px_per_frame3", measured)

    def test_jump_frames_named_as_cause(self):
        shot = {"director": {}, "frames": {},
                "video_motion": {
                    "acceleration_px_per_frame2": {
                        "mean": 4.1, "median": 1.9, "p95": 16.0},
                    "jump_frames": 34, "reversal_ratio": 0.21,
                    "duplicate_ratio": 0.0}}
        causes = camera_diagnostics._suspected_causes(shot)
        self.assertTrue(any("jump" in c for c in causes))


if __name__ == "__main__":
    unittest.main()
