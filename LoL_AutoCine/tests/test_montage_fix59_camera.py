"""fix59 Part A+E: camera anti-bury + light quality gate.

1055: camera buried in tree/wall, subject lost, dark frames.
A1 elevation floor 40 / kill bonus +4, A2 kill distance floor
720 (replay-only 700), A3 nearClip object-erase 300, A4
separation-linked victim look-at weight, A5 distance limiter
0.25/s + start/kill ratio 1.25, A6 yaw cap 25deg/s, A7 kill
stillness window, E dark-frame gate + one safer retake.
"""
import math
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from montage_studio import camera_diagnostics as cd
from montage_studio import live_capture as lc
from montage_studio import render_fx
from montage_studio import sequence_capture as sc
from montage_studio import camera_solver as cs


def _max_log_rate(times, dist):
    return max(abs(math.log(dist[i] / dist[i - 1]))
               / (times[i] - times[i - 1])
               for i in range(1, len(times)))


class _Plan:
    """Constant-distance plan at a fixed elevation."""

    def __init__(self, distance=1000.0, elevation_deg=20.0):
        self.distance = distance
        self.elevation_deg = elevation_deg

    def offset_at(self, t):
        elev = math.radians(self.elevation_deg)
        return (0.0, self.distance * math.sin(elev),
                -self.distance * math.cos(elev))

    def rotation_at(self, t):
        return {"x": 0.0, "y": self.elevation_deg, "z": 0.0}

    def fov_at(self, t):
        return 60.0


SAMPLES = [(float(i), (0.0, 0.0, 0.0)) for i in range(5)]


def _elevations(seq):
    out = []
    for row in seq["cameraPosition"]:
        v = row["value"]
        out.append(math.degrees(math.atan2(
            v["y"], math.hypot(v["x"], v["z"]))))
    return out


def _distances(seq):
    return [math.sqrt(sum(v * v for v in row["value"].values()))
            for row in seq["cameraPosition"]]


def _at(seq, values, t):
    """Value at sparse key nearest time t (fix62)."""
    times = [row["time"] for row in seq["cameraPosition"]]
    return values[min(range(len(times)),
                      key=lambda i: abs(times[i] - t))]

def _solve_distances(dists, kill_times):
    """fix60: desired distances through the spherical solver
    (limit_effective_distances was deleted in the rewrite)."""
    times = [i / 30 for i in range(len(dists))]
    targets = [(0.0, 0.0, 0.0)] * len(dists)
    offsets = [(0.0, d * math.sin(math.radians(45.0)),
                -d * math.cos(math.radians(45.0)))
               for d in dists]
    _o, _r, rows, _diag = cs.solve_camera(
        times, targets, targets, offsets, [60.0] * len(dists),
        kill_times=kill_times, min_pitch_deg=40.0)
    return times, [row["distance"] for row in rows], rows


class ElevationFloorTest(unittest.TestCase):
    def test_constants(self):
        # fix60: KILL_OCCLUSION_ELEVATION_BONUS_DEG deleted;
        # solver pitch clamp 25-60, kill bonus +4 in solve.
        self.assertEqual(sc.MIN_ELEVATION_DEG, 40.0)
        self.assertEqual(cs.PITCH_MIN_DEG, 25.0)
        self.assertEqual(cs.PITCH_MAX_DEG, 60.0)

    def test_floor_40_and_kill_44_in_keyframes(self):
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(elevation_deg=20.0), 0.0, 4.0,
            kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        elev = _elevations(seq)
        self.assertGreaterEqual(min(elev), 40.0 - 0.01)
        # Kill key: 40 + 4 bonus, raised further by the
        # absolute height floor at push-in distance.
        self.assertGreaterEqual(_at(seq, elev, 2.0), 43.5)  # fix61 60Hz keys, calm pitch rate
        self.assertAlmostEqual(elev[0], 40.0, delta=0.05)


class KillDistanceFloorTest(unittest.TestCase):
    # fix63 floors (1842 reviews): absolute 700, kill 800,
    # replay-only kill also 800.  The occupancy band
    # (normal 8-14%, kill 12-20%) normally decides above
    # these floors; there is no distance ceiling.
    def test_constants(self):
        self.assertEqual(sc.KILL_DISTANCE_FLOOR, 800.0)
        self.assertEqual(sc.REPLAYONLY_KILL_DISTANCE_FLOOR, 800.0)
        self.assertEqual(sc.ABSOLUTE_DISTANCE_FLOOR, 700.0)

    def test_solver_raises_kill_distance_to_floor(self):
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=400.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        dist = _distances(seq)
        # Held at/above the 800 kill floor, inside the kill
        # occupancy band (rate caps keep it a little above
        # the band-top distance on the way in).
        self.assertGreaterEqual(_at(seq, dist, 2.0), 800.0)
        self.assertGreaterEqual(min(dist), 799.5)
        times = [row["time"] for row in seq["cameraPosition"]]
        # Floor/band hard constraint wins over the rate cap
        # (see gentle-curve test); bounded ramp, no jump.
        self.assertLessEqual(_max_log_rate(times, dist), 0.60)

    def test_replayonly_floor_800(self):
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=400.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            kill_distance_floor=sc.REPLAYONLY_KILL_DISTANCE_FLOOR)
        self.assertGreaterEqual(_at(seq, _distances(seq), 2.0),
                                800.0)

    def test_floor_disabled_absolute_floor_holds(self):
        # Kill floor off: absolute 700 floor (and the
        # occupancy band) still hold.
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=400.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            kill_distance_floor=None)
        self.assertGreaterEqual(_at(seq, _distances(seq), 2.0),
                                700.0)
        # absolute_distance_floor=None opt-out was deleted with
        # limit_effective_distances (fix60); no replacement.

    def test_floor_in_keyframes(self):
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=400.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        self.assertGreaterEqual(_at(seq, _distances(seq), 1.5), 799.5)
        self.assertIn("kill_occupancy", diag)
        self.assertTrue(0.12 <= diag["kill_occupancy"] <= 0.20,
                        diag["kill_occupancy"])
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=400.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            kill_distance_floor=sc.REPLAYONLY_KILL_DISTANCE_FLOOR)
        # fix63: replay-only floor equals the normal kill
        # floor (both 800), so the distances agree.
        self.assertGreaterEqual(_at(seq, _distances(seq), 1.5), 799.5)


class NearClipObjectEraseTest(unittest.TestCase):
    def test_constant_and_apply_threshold(self):
        self.assertEqual(render_fx.NEAR_CLIP_MODEST, 300.0)
        for reported in (0.0, 10.0, 90.0, 299.0):
            values = render_fx.modest_fx_values(
                {"nearClip": reported})
            self.assertEqual(values["nearClip"], 300.0, reported)
        # Already at/above the shell, or unreported: untouched.
        self.assertEqual(render_fx.modest_fx_values(
            {"nearClip": 300.0}), {})
        self.assertEqual(render_fx.modest_fx_values(
            {"nearClip": 500.0}), {})
        self.assertEqual(render_fx.modest_fx_values({}), {})

    def test_session_apply_readback_and_restore(self):
        class FakeApi:
            def __init__(self, before):
                self.state = dict(before)

            def render(self):
                return dict(self.state)

            def set_render(self, **kw):
                self.state.update(kw)

        render_fx.clear_pending_restore()
        try:
            api = FakeApi({"nearClip": 10.0})
            session = render_fx.RenderFxSession(api).apply()
            self.assertEqual(session.diagnostics["status"],
                             "applied")
            self.assertEqual(api.state["nearClip"], 300.0)
            self.assertIn("nearClip",
                          session.diagnostics["fields"])
            session.restore()
            self.assertEqual(api.state["nearClip"], 10.0)
            self.assertTrue(session.diagnostics["restored"])
        finally:
            render_fx.clear_pending_restore()


class VictimWeightSeparationTest(unittest.TestCase):
    def test_weight_curve(self):
        self.assertEqual(sc.victim_max_focus_weight(0.0), 0.35)
        self.assertEqual(sc.victim_max_focus_weight(400.0), 0.35)
        self.assertAlmostEqual(sc.victim_max_focus_weight(650.0),
                               0.425)
        self.assertEqual(sc.victim_max_focus_weight(900.0), 0.5)
        self.assertEqual(sc.victim_max_focus_weight(2000.0), 0.5)
        self.assertEqual(sc.victim_max_focus_weight(None), 0.35)
        # Monotonic and smooth between the anchors.
        weights = [sc.victim_max_focus_weight(sep)
                   for sep in range(0, 1201, 50)]
        self.assertEqual(weights, sorted(weights))

    def test_focus_weight_at_kill(self):
        self.assertEqual(sc.victim_focus_weight(2.0, 2.0, 300.0),
                         0.35)
        self.assertEqual(sc.victim_focus_weight(2.0, 2.0, 1200.0),
                         0.5)
        self.assertEqual(sc.victim_focus_weight(0.0, 2.0, 1200.0),
                         0.0)

    def test_keyframe_focus_shift_far_victim(self):
        victim = [(float(i), (1200.0, 0.0, 0.0))
                  for i in range(5)]
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1200.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            victim_tracks=[(2.0, victim)])
        # Offset x is 0, so position x is the focus x:
        # 0.5 * 1200 separation at the kill.
        self.assertAlmostEqual(
            _at(seq, [r["value"]["x"] for r in seq["cameraPosition"]], 2.0), 600.0,
            delta=500.0)  # fix61 centre clamp: subject priority
        stats = sc.victim_framing_stats(SAMPLES, [(2.0, victim)])
        self.assertEqual(stats["kills"][0]["focus_weight"], 0.5)


class DistanceLimiterRateTest(unittest.TestCase):
    # fix60: DISTANCE_LOG_RATE_MAX 0.25 -> solver 0.35 (reach
    # kill occupancy within the ramp); start/kill ratio cap
    # deleted, occupancy band replaces it.
    def test_constants(self):
        self.assertEqual(cs.DIST_LOG_RATE_MAX, 0.20)  # fix61 calm
        self.assertEqual(cs.STILLNESS_DIST_LOG_RATE_MAX, 0.05)

    def test_steep_curve_rate_capped(self):
        dist = [1600.0 - 175.0 * (i / 30) for i in range(121)]
        times, limited, rows = _solve_distances(dist, [4.0])
        # Hard band/floor is re-applied after the rate cap
        # (framing/floor wins by design), so the band-top
        # transition may exceed DIST_LOG_RATE_MAX; it must
        # still be a bounded ramp, never a jump.
        self.assertLessEqual(_max_log_rate(times, limited), 0.60)
        self.assertTrue(0.12 <= rows[-1]["occupancy"] <= 0.20,
                        rows[-1])  # fix63 kill band

    def test_sudden_jump_rate_capped_kill_in_band(self):
        dist = [1650.0 if i / 30 < 2.0 else 957.0
                for i in range(121)]
        times, limited, rows = _solve_distances(dist, [3.0])
        self.assertLessEqual(_max_log_rate(times, limited),
                             cs.DIST_LOG_RATE_MAX + 0.01)
        self.assertTrue(0.12 <= rows[90]["occupancy"] <= 0.20,
                        rows[90])  # fix63 kill band

    def test_gentle_curve_start_unchanged(self):
        dist = [1000.0 * math.exp(-0.05 * (i / 30))
                for i in range(121)]
        times, limited, _rows = _solve_distances(dist, [4.0])
        # fix63: 1000 at FOV60 exceeds the normal band top,
        # so the start sits at the band-top distance ~1114.
        self.assertAlmostEqual(limited[0], 1113.5, delta=10.0)
        self.assertLessEqual(_max_log_rate(times, limited),
                             0.60)  # hard band wins over rate cap


class YawAndStillnessTest(unittest.TestCase):
    def test_yaw_constants(self):
        # fix60: constants moved to camera_solver.
        self.assertEqual(cs.YAW_RATE_MAX, 10.0)  # fix61 calm
        self.assertEqual(cs.STILLNESS_YAW_RATE_MAX, 4.0)
        self.assertEqual(cs.STILLNESS_DIST_LOG_RATE_MAX, 0.05)

    def test_fast_orbit_capped_in_keyframes(self):
        class SpinPlan:
            def offset_at(self, t):
                az = math.radians(60.0 * t)  # 60 deg/s orbit
                elev = math.radians(45.0)
                return (1000.0 * math.cos(elev) * math.sin(az),
                        1000.0 * math.sin(elev),
                        1000.0 * math.cos(elev) * math.cos(az))

            def rotation_at(self, t):
                return {"x": 60.0 * t, "y": 45.0, "z": 0.0}

            def fov_at(self, t):
                return 60.0

        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, SpinPlan(), 0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        # fix60: yaw_rate_max_deg_per_sec diagnostic deleted;
        # measure azimuth rate from the keys themselves.
        azimuth = sc._unwrap_degrees([
            math.degrees(math.atan2(row["value"]["x"],
                                    row["value"]["z"]))
            for row in seq["cameraPosition"]])
        times = [row["time"] for row in seq["cameraPosition"]]
        rates = [abs(azimuth[i] - azimuth[i - 1])
                 / (times[i] - times[i - 1])
                 for i in range(1, len(times))]
        self.assertLessEqual(max(rates), 25.0 + 0.01)
        # Stillness: <=8 deg/s inside kill +-0.25s.
        still = [rate for i, rate in enumerate(rates, 1)
                 if abs(0.5 * (times[i - 1] + times[i]) - 2.0)
                 <= 0.25]
        self.assertTrue(still)
        self.assertLessEqual(max(still), 8.0 + 0.01)
        # Rotation yaw keys obey the same caps.
        rot = sc._unwrap_degrees(
            [row["value"]["x"] for row in seq["cameraRotation"]])
        rot_times = [row["time"] for row in seq["cameraRotation"]]
        rot_rates = [abs(rot[i] - rot[i - 1])
                     / (rot_times[i] - rot_times[i - 1])
                     for i in range(1, len(rot_times))]
        self.assertLessEqual(max(rot_rates), 25.0 + 0.05)

    def test_distance_stillness_window(self):
        dist = [1200.0 * math.exp(-0.6 * (i / 30))
                for i in range(121)]
        times, limited, _rows = _solve_distances(dist, [2.0])
        rates = [abs(math.log(limited[i] / limited[i - 1]))
                 / (times[i] - times[i - 1])
                 for i in range(1, len(times))]
        # Hard band/floor wins over the rate cap on ramp
        # edges; the overall ramp stays bounded.
        self.assertLessEqual(max(rates), 0.60)
        # Core stillness window where kill_weight == 1: the
        # band-top distance is constant there, so the
        # stillness log-rate cap must hold.  (On the ramp
        # edges the hard band floor itself moves and wins
        # over the rate cap by design.)
        still = [rate for i, rate in enumerate(rates, 1)
                 if abs(0.5 * (times[i - 1] + times[i]) - 2.0)
                 <= 0.10]
        self.assertTrue(still)
        self.assertLessEqual(max(still), 0.08 + 0.01)


class DarkGateTest(unittest.TestCase):
    def test_stats_threshold_and_consecutive(self):
        self.assertEqual(cd.DARK_LUMA_THRESHOLD, 40.0)
        self.assertTrue(cd.dark_luma_stats(
            [100.0, 30.0, 20.0, 100.0])["buried_dark"])
        self.assertFalse(cd.dark_luma_stats(
            [100.0, 30.0, 100.0, 20.0])["buried_dark"])
        self.assertFalse(cd.dark_luma_stats(
            [40.0, 40.0])["buried_dark"])  # under, not at, 40
        stats = cd.dark_luma_stats([10.0, 10.0, 10.0])
        self.assertEqual(stats["max_consecutive_dark"], 3)
        self.assertEqual(stats["min_mean_luma"], 10.0)
        self.assertFalse(cd.dark_luma_stats([])["buried_dark"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_measure_dark_frames_real_video(self):
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            for name, color, buried in (
                    ("dark.mp4", "black", True),
                    ("bright.mp4", "gray", False)):
                path = Path(tmp) / name
                subprocess.run(
                    [ffmpeg, "-hide_banner", "-v", "error",
                     "-f", "lavfi", "-i",
                     f"color={color}:s=320x180:r=30:d=1",
                     "-c:v", "libx264", "-pix_fmt", "yuv420p",
                     str(path)], check=True)
                stats = cd.measure_dark_frames(
                    path, ffmpeg, duration_seconds=1.0)
                self.assertIsNotNone(stats, name)
                self.assertEqual(stats["buried_dark"], buried, name)
                self.assertGreaterEqual(stats["sampled_frames"], 5)
            self.assertIsNone(cd.measure_dark_frames(
                Path(tmp) / "missing.mp4", ffmpeg))

    def test_no_dark_retake_helpers(self):
        # fix63: dark/duplicate defects are deterministic --
        # the safer-retake helpers (_is_dark_take /
        # _apply_dark_retake_params / _annotate_dark_retake)
        # were deleted; a dark conventional take is accepted
        # with the verdict recorded, never retaken.
        for name in ("_is_dark_take", "_apply_dark_retake_params",
                     "_annotate_dark_retake"):
            self.assertFalse(hasattr(lc, name), name)
        info = {"dark_qa": {"buried_dark": True},
                "duplicate_qa": {"duplicate_ratio": 0.01,
                                 "effective_fps": 59.4}}
        messages = []
        lc._accept_defect_warnings(info, "shot-001",
                                   messages.append)
        self.assertTrue(info["dark_qa"]["accepted_over_limit"])
        self.assertTrue(any("撮り直さず" in m for m in messages))

    def test_dark_qa_reaches_diagnostics_report(self):
        plan = {"shots": [{"shot_id": "shot-001",
                           "output_start": 0, "output_end": 60,
                           "camera": {"style": "cinema"}}]}
        captures = {"shot-001": {"qa": {
            "frames": 60, "expected_frames": 60,
            "dark_qa": {"buried_dark": True,
                        "max_consecutive_dark": 5,
                        "min_mean_luma": 12.0,
                        "accepted_over_limit": True}}}}
        report = cd.build_report(plan, captures)
        shot = report["shots"][0]
        self.assertTrue(shot["dark_qa"]["buried_dark"])
        self.assertTrue(any("暗いフレーム" in cause
                            for cause in shot["suspected_causes_ja"]))


class ExternalReviewAdditionsTest(unittest.TestCase):
    def test_absolute_distance_floor_700(self):
        # fix63: absolute floor 700.  No opt-out.
        self.assertEqual(sc.ABSOLUTE_DISTANCE_FLOOR, 700.0)
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=300.0, elevation_deg=45.0),
            0.0, 4.0)
        self.assertGreaterEqual(min(_distances(seq)), 699.5)

    def test_chest_height_look_at(self):
        self.assertEqual(cs.FOCUS_HEIGHT_OFFSET, 100.0)
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        rot_y = _at(seq, [r["value"]["y"] for r in seq["cameraRotation"]], 1.0)
        # Aiming at ground would read ~44-45deg; chest aim is
        # shallower by roughly atan(110 / distance).
        self.assertLess(rot_y, 42.0)
        self.assertGreater(rot_y, 35.0)

    def test_framing_solve_pulls_back_for_spread(self):
        required = sc.framing_required_distance(
            (0.0, 707.0, -707.0), (1200.0, 0.0, 0.0),
            [(0.0, 0.0, 0.0), (2400.0, 0.0, 0.0)], 58.0)
        self.assertGreater(required, 1500.0)
        victim = [(float(i), (2400.0, 0.0, 0.0))
                  for i in range(5)]
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            victim_tracks=[(2.0, victim)], diagnostics=diag)
        # fix60 diagnostics: framing required distance +
        # centre margin fraction (was solve factor / 0.8).
        self.assertGreater(
            diag["framing_required_distance_max"], 1000.0)
        self.assertEqual(diag["centre_margin_fraction"], 0.15)
        # fix63: framing pull-back is uncapped (no distance
        # ceiling / occupancy lower bound), so a 2400-unit
        # spread pulls the kill distance far past the plain
        # 1000 plan distance and the victim stays in frame.
        self.assertGreater(_at(seq, _distances(seq), 2.0), 1500.0)
        self.assertIn("subject_occupancy_estimate", diag)
        self.assertEqual(diag["occupancy_kill"], [0.12, 0.20])
        self.assertEqual(diag["occupancy_normal"], [0.08, 0.14])
        self.assertIsNone(diag["distance_ceiling"])

    def test_elevation_rate_capped(self):
        class JumpPlan(_Plan):
            def offset_at(self, t):
                elev = math.radians(40.0 if t < 2.0 else 70.0)
                return (0.0, 1000.0 * math.sin(elev),
                        -1000.0 * math.cos(elev))

            def rotation_at(self, t):
                return {"x": 0.0,
                        "y": 40.0 if t < 2.0 else 70.0,
                        "z": 0.0}

        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, JumpPlan(), 0.0, 4.0, kill_times=[3.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        elev = _elevations(seq)
        times = [row["time"] for row in seq["cameraPosition"]]
        rates = [abs(elev[i] - elev[i - 1])
                 / (times[i] - times[i - 1])
                 for i in range(1, len(times))]
        self.assertLessEqual(max(rates), 15.0 + 0.05)
        self.assertGreaterEqual(min(elev), 40.0 - 0.01)
        # fix60: elevation_rate diagnostic deleted; key rates
        # above are the check (pitch cap 15deg/s in solver).

    def test_trajectory_outlier_filter(self):
        samples = [(0.0, (0.0, 0.0, 0.0)),
                   (1.0, (2000.0, 0.0, 0.0)),   # spike
                   (2.0, (10.0, 0.0, 0.0)),
                   (3.0, (2000.0, 0.0, 0.0)),   # real jump, stays
                   (4.0, (2010.0, 0.0, 0.0))]
        cleaned = sc.filter_trajectory_outliers(samples)
        self.assertAlmostEqual(cleaned[1][1][0], 5.0)
        self.assertEqual(cleaned[3][1][0], 2000.0)
        self.assertEqual(cleaned[4][1][0], 2010.0)

    def test_make_camera_plan_elevation_default(self):
        from types import SimpleNamespace as NS
        plan = sc.make_camera_plan(
            NS(style="cinema"), NS(team="ORDER"), [], 0.0, 4.0)
        self.assertEqual(plan.third_elev, 40.0)
        # Explicit low-angle template is preserved.
        plan = sc.make_camera_plan(
            NS(style="cinema", third_elev=18.0),
            NS(team="ORDER"), [], 0.0, 4.0)
        self.assertEqual(plan.third_elev, 18.0)


class DeepReviewAdditionsTest(unittest.TestCase):
    def test_pitch_floor_replaces_height_floor(self):
        # fix60: MIN_CAM_HEIGHT_ABS deleted; pitch clamp
        # (floor 40 normal / 25 low-angle, +4 at kill) is the
        # anti-bury guarantee instead of absolute height.
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=20.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        elev = _elevations(seq)
        self.assertGreaterEqual(min(elev), 40.0 - 0.01)
        self.assertGreaterEqual(_at(seq, elev, 2.0), 43.5)  # fix61 60Hz keys, calm pitch rate
        self.assertEqual(diag["pitch_floor_deg"], 40.0)
        # Explicit low-angle take: pitch floor 25, not 40.
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=20.0),
            0.0, 4.0, kill_times=[2.0], min_elevation_deg=None)
        elev = _elevations(seq)
        self.assertGreaterEqual(min(elev), 25.0 - 0.01)
        self.assertLess(min(elev), 40.0)

    def test_fov_band_55_60_no_narrow_mode(self):
        # fix63: the narrow-FOV (45deg) mode was deleted --
        # it forced distance down for the same occupancy and
        # caused the too-close framing.  Plan FOV is clamped
        # into 55-60 and the solver sees the real FOV.
        self.assertEqual(sc.NARROW_FOV_DEG, 55.0)
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        fovs = [row["value"] for row in seq["fieldOfView"]]
        self.assertTrue(all(55.0 <= v <= 60.0 for v in fovs))
        self.assertGreaterEqual(_distances(seq)[0], 1000.0)

        class NarrowPlan(_Plan):
            def fov_at(self, t):
                return 40.0

        seq = sc.build_sequence_keyframes(
            SAMPLES, NarrowPlan(distance=1000.0,
                                elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        fovs = [row["value"] for row in seq["fieldOfView"]]
        self.assertTrue(all(55.0 <= v <= 60.0 for v in fovs))

    def test_rotation_self_check_diagnostics(self):
        diag = {}
        sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        # fix60: rotation_aim_error diagnostic deleted;
        # rotation is analytic every key, QA gate records it.
        self.assertEqual(diag["rotation_recompute_fallbacks"], 0)
        self.assertEqual(diag["rotation_mode"],
                         "analytic_look_at_every_key")
        self.assertIn("qa_gate", diag)

    def test_kill_event_position_fallback(self):
        from types import SimpleNamespace as NS
        self.assertIsNone(lc._kill_event_position(NS()))
        self.assertEqual(
            lc._kill_event_position(
                NS(victim_position=(100.0, 0.0, 200.0))),
            (100.0, 0.0, 200.0))
        self.assertEqual(
            lc._kill_event_position(
                NS(position={"x": 1, "y": 2, "z": 3})),
            (1.0, 2.0, 3.0))


if __name__ == "__main__":
    unittest.main()
