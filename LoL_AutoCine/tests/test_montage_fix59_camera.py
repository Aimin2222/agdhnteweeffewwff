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


class ElevationFloorTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(sc.MIN_ELEVATION_DEG, 40.0)
        self.assertEqual(sc.KILL_OCCLUSION_ELEVATION_BONUS_DEG, 4.0)

    def test_floor_40_and_kill_44_in_keyframes(self):
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(elevation_deg=20.0), 0.0, 4.0,
            kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        elev = _elevations(seq)
        self.assertGreaterEqual(min(elev), 40.0 - 0.01)
        # Kill key: 40 + 4 bonus, raised further by the
        # absolute height floor at push-in distance.
        self.assertGreaterEqual(elev[60], 43.99)
        self.assertAlmostEqual(elev[0], 40.0, delta=0.05)


class KillDistanceFloorTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(sc.KILL_DISTANCE_FLOOR, 720.0)
        self.assertEqual(sc.REPLAYONLY_KILL_DISTANCE_FLOOR, 700.0)

    def test_limiter_raises_kill_distance_to_floor(self):
        times = [i / 30 for i in range(121)]
        limited, diag = sc.limit_effective_distances(
            times, [500.0] * 121, kill_times=[2.0])
        self.assertAlmostEqual(limited[60], 720.0, delta=0.5)
        # Full floor across the +-0.5s hold window.
        self.assertGreaterEqual(min(limited[45:76]), 719.5)
        # Enforcing the floor creates no zoom jump.
        self.assertLessEqual(_max_log_rate(times, limited),
                             sc.DISTANCE_LOG_RATE_MAX + 1e-9)
        self.assertEqual(diag["kill_distance_floor"], 720.0)
        self.assertGreater(diag["kill_distance_floor_applied_keys"], 0)
        self.assertAlmostEqual(diag["effective_distance_kill"],
                               720.0, delta=0.5)

    def test_replayonly_floor_700(self):
        times = [i / 30 for i in range(121)]
        limited, diag = sc.limit_effective_distances(
            times, [500.0] * 121, kill_times=[2.0],
            kill_distance_floor=sc.REPLAYONLY_KILL_DISTANCE_FLOOR)
        self.assertAlmostEqual(limited[60], 700.0, delta=0.5)
        self.assertEqual(diag["kill_distance_floor"], 700.0)

    def test_floor_disabled_and_no_kill(self):
        times = [i / 30 for i in range(121)]
        limited, diag = sc.limit_effective_distances(
            times, [500.0] * 121, kill_times=[2.0],
            kill_distance_floor=None)
        # Kill floor off, absolute 700 floor still holds.
        self.assertAlmostEqual(limited[60], 700.0, delta=0.5)
        self.assertIsNone(diag["kill_distance_floor"])
        limited, _diag = sc.limit_effective_distances(
            times, [500.0] * 121, kill_distance_floor=None,
            absolute_distance_floor=None)
        self.assertAlmostEqual(limited[60], 500.0, delta=0.5)

    def test_floor_in_keyframes(self):
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=600.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        dist = _distances(seq)
        self.assertGreaterEqual(dist[60], 719.5)
        self.assertEqual(diag["kill_distance_floor"], 720.0)
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=600.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            kill_distance_floor=sc.REPLAYONLY_KILL_DISTANCE_FLOOR)
        self.assertGreaterEqual(_distances(seq)[60], 699.5)
        self.assertLess(_distances(seq)[60], 719.5)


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
            seq["cameraPosition"][60]["value"]["x"], 600.0,
            delta=1.0)
        stats = sc.victim_framing_stats(SAMPLES, [(2.0, victim)])
        self.assertEqual(stats["kills"][0]["focus_weight"], 0.5)


class DistanceLimiterRateTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(sc.DISTANCE_LOG_RATE_MAX, 0.25)
        self.assertEqual(sc.START_KILL_DISTANCE_RATIO_MAX, 1.25)

    def test_steep_curve_rate_and_ratio_capped(self):
        times = [i / 30 for i in range(121)]
        dist = [1600.0 - 175.0 * t for t in times]  # 1600 -> 900
        limited, diag = sc.limit_effective_distances(
            times, dist, kill_times=[4.0])
        self.assertLessEqual(_max_log_rate(times, limited),
                             0.25 + 1e-9)
        self.assertLessEqual(diag["start_kill_distance_ratio"],
                             1.25 + 1e-9)
        self.assertEqual(diag["distance_log_rate_max"], 0.25)

    def test_sudden_jump_rate_capped_kill_preserved(self):
        times = [i / 30 for i in range(121)]
        dist = [1650.0 if t < 2.0 else 957.0 for t in times]
        limited, diag = sc.limit_effective_distances(
            times, dist, kill_times=[3.0])
        self.assertLessEqual(_max_log_rate(times, limited),
                             0.25 + 1e-9)
        self.assertAlmostEqual(diag["effective_distance_kill"],
                               957.0, delta=2.0)

    def test_gentle_curve_unchanged(self):
        times = [i / 30 for i in range(121)]
        dist = [1000.0 * math.exp(-0.05 * t) for t in times]
        limited, _diag = sc.limit_effective_distances(
            times, dist, kill_times=[4.0])
        for got, want in zip(limited, dist):
            self.assertAlmostEqual(got, want, delta=want * 0.01)


class YawAndStillnessTest(unittest.TestCase):
    def test_yaw_constants(self):
        self.assertEqual(sc.YAW_RATE_MAX_DEG_PER_SEC, 25.0)
        self.assertEqual(
            sc.KILL_STILLNESS_YAW_RATE_MAX_DEG_PER_SEC, 8.0)
        self.assertEqual(
            sc.KILL_STILLNESS_DISTANCE_LOG_RATE_MAX, 0.08)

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
        self.assertLessEqual(diag["yaw_rate_max_deg_per_sec"],
                             25.0 + 0.01)
        # Offset azimuth rate from the keys themselves.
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
        times = [i / 30 for i in range(121)]
        dist = [1200.0 * math.exp(-0.6 * t) for t in times]
        limited, _diag = sc.limit_effective_distances(
            times, dist, kill_times=[2.0],
            kill_distance_floor=None)
        rates = [abs(math.log(limited[i] / limited[i - 1]))
                 / (times[i] - times[i - 1])
                 for i in range(1, len(times))]
        self.assertLessEqual(max(rates), 0.25 + 1e-9)
        still = [rate for i, rate in enumerate(rates, 1)
                 if abs(0.5 * (times[i - 1] + times[i]) - 2.0)
                 <= 0.25]
        self.assertTrue(still)
        self.assertLessEqual(max(still), 0.08 + 1e-9)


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

    def test_retake_helpers(self):
        self.assertTrue(lc._is_dark_take(
            {"dark_qa": {"buried_dark": True}}))
        self.assertFalse(lc._is_dark_take(
            {"dark_qa": {"buried_dark": False}}))
        self.assertFalse(lc._is_dark_take({}))
        self.assertFalse(lc._is_dark_take(None))
        tpl = SimpleNamespace(third_elev=38.0, third_dist=900.0,
                              elev_start=44.0, elev_end=34.0)
        record = lc._apply_dark_retake_params(tpl)
        self.assertEqual(tpl.third_elev, 46.0)
        self.assertEqual(tpl.elev_start, 52.0)
        self.assertEqual(tpl.elev_end, 42.0)
        self.assertAlmostEqual(tpl.third_dist, 1035.0)
        self.assertEqual(record["elevation_bonus_deg"], 8.0)
        self.assertEqual(record["distance_scale"], 1.15)
        info = {"dark_qa": {"buried_dark": True}}
        lc._annotate_dark_retake(info, {"buried_dark": True}, 1,
                                 record,
                                 second_failure="boom")
        self.assertTrue(info["dark_qa"]["accepted_over_limit"])
        self.assertEqual(info["dark_qa"]["retake"]["kept_attempt"],
                         1)
        self.assertEqual(
            info["dark_qa"]["retake"]["second_failure"], "boom")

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
        self.assertEqual(sc.ABSOLUTE_DISTANCE_FLOOR, 700.0)
        times = [i / 30 for i in range(121)]
        limited, diag = sc.limit_effective_distances(
            times, [500.0] * 121)  # no kill: floor still holds
        self.assertGreaterEqual(min(limited), 699.5)
        self.assertEqual(diag["absolute_distance_floor"], 700.0)
        limited, _diag = sc.limit_effective_distances(
            times, [500.0] * 121, absolute_distance_floor=None)
        self.assertAlmostEqual(min(limited), 500.0, delta=0.5)

    def test_chest_height_look_at(self):
        self.assertEqual(sc.FOCUS_HEIGHT_OFFSET, 100.0)
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG)
        rot_y = seq["cameraRotation"][60]["value"]["y"]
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
        self.assertGreater(diag["framing_solve_max_factor"], 1.0)
        self.assertEqual(diag["framing_inner_fraction"], 0.8)
        # Spread clamp pulled the kill distance well past the
        # plain victim-factor distance, subject to rate caps.
        self.assertGreater(_distances(seq)[60], 1300.0)
        self.assertIn("subject_occupancy_estimate", diag)
        self.assertEqual(diag["occupancy_target_kill"],
                         [0.35, 0.45])
        self.assertEqual(diag["center_offset_target_max"], 0.05)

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
        self.assertLessEqual(
            diag["elevation_rate_max_deg_per_sec"], 15.0 + 0.05)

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
    def test_absolute_height_floor(self):
        self.assertEqual(sc.MIN_CAM_HEIGHT_ABS, 550.0)
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=20.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        heights = [row["value"]["y"]
                   for row in seq["cameraPosition"]]
        self.assertGreaterEqual(min(heights), 549.0)
        self.assertEqual(diag["min_cam_height_abs"], 550.0)
        # Explicit low-angle take is exempt.
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=20.0),
            0.0, 4.0, kill_times=[2.0], min_elevation_deg=None)
        heights = [row["value"]["y"]
                   for row in seq["cameraPosition"]]
        self.assertLess(min(heights), 550.0)

    def test_narrow_fov_longer_distance_same_framing(self):
        diag = {}
        seq = sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            narrow_fov_deg=sc.NARROW_FOV_DEG, diagnostics=diag)
        fovs = [row["value"] for row in seq["fieldOfView"]]
        self.assertLessEqual(max(fovs), 45.0 + 1e-9)
        # Plan fov 60 in _Plan? No: _Plan fov is 60, distance
        # scaled by tan30/tan22.5 = 1.39 before push-in/limiter.
        self.assertGreater(_distances(seq)[0], 1250.0)

    def test_rotation_self_check_diagnostics(self):
        diag = {}
        sc.build_sequence_keyframes(
            SAMPLES, _Plan(distance=1000.0, elevation_deg=45.0),
            0.0, 4.0, kill_times=[2.0],
            min_elevation_deg=sc.MIN_ELEVATION_DEG,
            diagnostics=diag)
        self.assertEqual(diag["rotation_recompute_fallbacks"], 0)
        self.assertLess(diag["rotation_aim_error_max_deg"], 2.0)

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
