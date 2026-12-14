"""fix35-B tests: one-scan all-camera filming, direction angles,
sequence blend/smoothing, top-view rig, diagnostics cut exclusion.

Synthetic data only (fake replay backend + FFmpeg lavfi takes).

Run from this directory:
    python3 tests/test_montage_fix35_onecapture_angles.py
"""
from __future__ import annotations

import copy
import json
import math
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio import camera_diagnostics, media
from montage_studio.capture_bridge import bind_capture_arguments
from montage_studio.live_capture import (
    Backend, capture_shots_with_multiangle, validate_take)
from montage_studio.multiangle import extra_angles, slice_windows
from montage_studio.planner import PlanError
from montage_studio.sequence_capture import (
    build_sequence_keyframes, make_camera_plan, smooth_trajectory)
from core.effects import Template
from core.players import Player
from core.scanner import ScanResult
from test_montage_studio_preview import EVENTS, SYNC, plan

ALL_STYLES = ["lolnam_cinema", "third", "cinema_top"]


class ExtraAnglesDirectionTests(unittest.TestCase):
    def test_direction_angles_in_priority_order(self):
        angles = extra_angles("lolnam_cinema", ALL_STYLES)
        # fix59: default extra angles 5 -> 3 (speed); priority
        # order of the full catalogue is unchanged.
        self.assertEqual([a["key"] for a in angles],
                         ["opposite", "low", "top"])
        self.assertEqual(angles[0]["params"]["third_yaw"], 180.0)
        by_key = {a["key"]: a for a in extra_angles(
            "lolnam_cinema", ALL_STYLES, limit=20)}
        self.assertEqual(by_key["side_lr"]["params"]["third_yaw"], 90.0)
        self.assertGreater(by_key["side_lr"]["params"]["yaw_sweep"], 0)
        self.assertLess(by_key["rise"]["params"]["elev_start"],
                        by_key["rise"]["params"]["elev_end"])

    def test_all_direction_variants_exist(self):
        angles = extra_angles("lolnam_cinema", ALL_STYLES, limit=20)
        keys = [a["key"] for a in angles]
        for key in ("opposite", "low", "top", "side_lr", "rise",
                    "fall", "side_rl", "diagonal", "dolly_in",
                    "dolly_out", "third", "reverse"):
            self.assertIn(key, keys)
        by_key = {a["key"]: a for a in angles}
        self.assertLess(by_key["fall"]["params"]["elev_end"],
                        by_key["fall"]["params"]["elev_start"])
        self.assertLess(by_key["side_rl"]["params"]["yaw_sweep"], 0)
        self.assertEqual(by_key["diagonal"]["params"]["third_yaw"],
                         135.0)
        self.assertLess(by_key["dolly_in"]["params"]["dist_end"],
                        by_key["dolly_in"]["params"]["dist_start"])
        self.assertGreater(by_key["dolly_out"]["params"]["dist_end"],
                           by_key["dolly_out"]["params"]["dist_start"])

    def test_finale_leads_with_spiral(self):
        angles = extra_angles("lolnam_cinema", ALL_STYLES,
                              is_finale=True)
        self.assertEqual(angles[0]["key"], "spiral")
        self.assertLess(angles[0]["params"]["elev_start"],
                        angles[0]["params"]["elev_end"])
        self.assertGreater(angles[0]["params"]["yaw_sweep"], 0)

    def test_approved_filter_and_plain_duplicate(self):
        angles = extra_angles("third", ["third"], limit=20)
        self.assertNotIn("third", [a["key"] for a in angles])
        self.assertTrue(all(a["style"] == "third" for a in angles))
        self.assertEqual(extra_angles("third", []), [])

    def test_kill_window_stays_normal_with_many_angles(self):
        windows = slice_windows(5.0, [2.5], 6)
        for t in (1.9, 2.5, 3.09):
            window = [w for w in windows
                      if w["start"] <= t < w["end"]][0]
            self.assertEqual(window["angle"], 0, t)
        self.assertEqual(windows[0]["start"], 0.0)
        self.assertAlmostEqual(windows[-1]["end"], 5.0)


class BindDirectionParamsTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.events = copy.deepcopy(EVENTS)
        self.scan = ScanResult(3, [], 9., True, copy.deepcopy(EVENTS))
        self.player = Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                             selection_name="Ahri")

    def bind(self, **overrides):
        opts = dict(sync=SYNC, source_events=self.events, scan=self.scan,
                    player=self.player, aliases=["Owner"],
                    approved={"BLUE": ALL_STYLES},
                    same_replay_confirmed=True)
        opts.update(overrides)
        return bind_capture_arguments(self.plan["shots"][0], **opts)

    def test_opposite_side_yaw_reaches_template(self):
        args = self.bind(angle_style="lolnam_cinema",
                         angle_params={"third_yaw": 180.0,
                                       "motion_arc": 4.0})
        self.assertEqual(args.template.third_yaw, 180.0)

    def test_time_varying_params_carried_and_sweep_capped(self):
        args = self.bind(angle_style="third",
                         angle_params={"third_yaw": 90.0,
                                       "yaw_sweep": 40.0,
                                       "elev_start": 15.0,
                                       "elev_end": 50.0,
                                       "dist_start": 0.85,
                                       "dist_end": 1.35})
        tpl = args.template
        self.assertEqual(tpl.third_yaw, 90.0)
        # 3.0s shot: sweep cap 8deg/s -> at most 24deg, sign kept.
        self.assertGreater(tpl.yaw_sweep, 0)
        self.assertLessEqual(tpl.yaw_sweep, 24.0)
        self.assertEqual((tpl.elev_start, tpl.elev_end), (15.0, 50.0))
        self.assertEqual((tpl.dist_start, tpl.dist_end), (0.85, 1.35))

    def test_out_of_range_direction_params_refused(self):
        for params in ({"third_yaw": 181.0}, {"yaw_sweep": 91.0},
                       {"elev_start": 100.0}, {"dist_end": 3.0}):
            with self.subTest(params=params), \
                    self.assertRaises(PlanError):
                self.bind(angle_style="third", angle_params=params)

    def test_normal_take_has_no_direction_params(self):
        args = self.bind()
        self.assertEqual(args.template.third_yaw, 0.0)
        self.assertFalse(hasattr(args.template, "elev_start"))


class DirectionalPlanTests(unittest.TestCase):
    def make(self, **attrs):
        template = Template(style="third", intensity="natural",
                            motion_arc=0.0, third_dist=1000.0,
                            third_elev=38.0, smart_composition=False,
                            scene_keyframes=[])
        for key, value in attrs.items():
            setattr(template, key, value)
        return make_camera_plan(
            template, SimpleNamespace(team="ORDER"),
            [SimpleNamespace(time=102.0)], 100.0, 104.0,
            initial_offset=(0.0, 500.0, -1000.0))

    @staticmethod
    def elevation(offset):
        return math.degrees(math.atan2(
            offset[1], math.hypot(offset[0], offset[2])))

    def test_rise_and_fall_elevation(self):
        rise = self.make(elev_start=15.0, elev_end=50.0)
        self.assertAlmostEqual(self.elevation(rise.offset_at(100.0)),
                               15.0, places=4)
        self.assertAlmostEqual(self.elevation(rise.offset_at(104.0)),
                               50.0, places=4)
        fall = self.make(elev_start=54.0, elev_end=20.0)
        self.assertAlmostEqual(self.elevation(fall.offset_at(100.0)),
                               54.0, places=4)
        self.assertAlmostEqual(self.elevation(fall.offset_at(104.0)),
                               20.0, places=4)

    def test_dolly_distance_factors(self):
        plan_in = self.make(dist_start=1.6, dist_end=0.75)
        start = math.sqrt(sum(v * v for v in plan_in.offset_at(100.0)))
        end = math.sqrt(sum(v * v for v in plan_in.offset_at(104.0)))
        self.assertAlmostEqual(end / start, 0.75 / 1.6, places=4)

    def test_side_sweep_rotates_azimuth(self):
        side = self.make(third_yaw=90.0, yaw_sweep=40.0)
        def azimuth(t):
            x, _y, z = side.offset_at(t)
            return math.degrees(math.atan2(x, -z))
        # Base heading is -z; +90 yaw puts the camera on +x side,
        # sweeping from 70 to 110 degrees across the shot.
        self.assertAlmostEqual(azimuth(100.0), 70.0, delta=2.0)
        self.assertAlmostEqual(azimuth(104.0), 110.0, delta=2.0)
        self.assertIsNotNone(side.rotation_at(102.0))

    def test_opposite_side_offset_flips(self):
        normal = self.make()
        opposite = self.make(third_yaw=180.0)
        self.assertLess(normal.offset_at(102.0)[2], 0)
        self.assertGreater(opposite.offset_at(102.0)[2], 0)


class BlendAndSmoothingTests(unittest.TestCase):
    class FakePlan:
        def offset_at(self, t):
            return (10.0, 20.0, 30.0)

        def rotation_at(self, t):
            return {"x": 1.0, "y": 2.0, "z": 0.0}

        def fov_at(self, t):
            return 55.0

    def test_interior_keys_linear_anchor_start_smooth_end(self):
        samples = [(100.0, (0.0, 0.0, 0.0)),
                   (102.0, (200.0, 0.0, -100.0))]
        seq = build_sequence_keyframes(samples, self.FakePlan(),
                                       100.0, 102.0, step=0.5)
        # fix60: first key direct-set with linear blend (no
        # ease-in from a previous cut pose); interior linear;
        # final key smoothStep. FOV eases on every key (fix40).
        for channel in ("cameraPosition", "cameraRotation"):
            blends = [k["blend"] for k in seq[channel]]
            self.assertEqual(blends[0], "linear", channel)
            self.assertEqual(blends[-1], "smoothStep", channel)
            self.assertTrue(all(b == "linear" for b in blends[1:-1]),
                            channel)
        self.assertTrue(all(k["blend"] == "smoothStep"
                            for k in seq["fieldOfView"]))

    def test_smoothing_keeps_linear_motion_exact(self):
        samples = [(float(i), (i * 100.0, 0.0, -i * 50.0))
                   for i in range(9)]
        smoothed = smooth_trajectory(samples)
        for (t, xyz), (_t, raw) in zip(smoothed, samples):
            self.assertAlmostEqual(xyz[0], raw[0], places=6)
            self.assertAlmostEqual(xyz[2], raw[2], places=6)

    def test_smoothing_reduces_jitter(self):
        rng = np.random.default_rng(7)
        samples = [(i * 0.1, (i * 10.0 + rng.normal(0, 30), 0.0, 0.0))
                   for i in range(51)]
        def accel(rows):
            xs = [xyz[0] for _t, xyz in rows]
            return float(np.mean(np.abs(np.diff(xs, n=2))))
        self.assertLess(accel(smooth_trajectory(samples)),
                        accel(samples) * 0.6)


class DiagnosticsCutExclusionTests(unittest.TestCase):
    def frames_with_cut(self):
        rng = np.random.default_rng(3)
        base_a = rng.integers(0, 255, (90, 160)).astype(np.uint8)
        base_b = rng.integers(0, 255, (90, 160)).astype(np.uint8)
        frames = [np.roll(base_a, i, axis=1) for i in range(30)]
        frames += [np.roll(base_b, i, axis=1) for i in range(30)]
        return np.array(frames)

    def test_cut_boundary_excluded(self):
        frames = self.frames_with_cut()
        raw = camera_diagnostics.measure_motion_frames(frames)
        cut = camera_diagnostics.measure_motion_frames(
            frames, cut_frames=[30])
        self.assertEqual(cut["cut_frames_excluded"], 1)
        self.assertLess(
            cut["acceleration_px_per_frame2"]["max"],
            raw["acceleration_px_per_frame2"]["max"])
        self.assertLessEqual(cut["jump_frames"], raw["jump_frames"])


def _fake_backend(record):
    roster = [Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                     selection_name="Ahri")] + [
        Player(i, f"Other{i}", f"Other{i}#X", "", f"Champ{i}",
               "ORDER" if i < 5 else "CHAOS",
               selection_name=f"Champ{i}") for i in range(1, 10)]

    class FakeAPI:
        def __init__(self):
            self.pb = {"time": 1.0, "length": 9.0, "paused": True,
                       "speed": 1.0, "seeking": False}
            self.state = {"selectionName": "Ahri", "cameraMode": "top",
                          "cameraAttached": True,
                          "selectionOffset": {"x": 0., "y": 0., "z": 0.},
                          "cameraRotation": {"x": 0., "y": 50., "z": 0.},
                          "fieldOfView": 65.}
            self.closed = False
            self.scan_calls = 0
            self.seek_calls = []
            self.hud_hides = 0
            self.hud_restores = 0
            self.sequences = []

        def playback(self):
            if not self.pb["paused"]:
                self.pb["time"] = min(9.0, self.pb["time"] + 0.1)
            return copy.deepcopy(self.pb)

        def render(self):
            state = copy.deepcopy(self.state)
            # Target moves along +x at 100 units/s; with the fps
            # attach (selectionOffset 0) cameraPosition is the
            # target position sample_target_trajectory estimates.
            state["cameraPosition"] = {
                "x": self.pb["time"] * 100.0, "y": 0.0, "z": 0.0}
            return state

        def set_playback(self, **values):
            self.pb.update(values)

        def set_render(self, **values):
            if values.get("interfaceAll") is False:
                self.hud_hides += 1
            if values.get("interfaceAll") is True:
                self.hud_restores += 1
            self.state.update(values)

        def seek(self, time):
            self.seek_calls.append(time)
            self.pb["time"] = time
            return time

        def post(self, path, body):
            if path == "/replay/sequence" and body:
                self.sequences.append(copy.deepcopy(body))
            return {"ok": True}

        def playerlist(self):
            return roster

        def close(self):
            self.closed = True

    class FakeSource:
        def start(self):
            pass

        def stop(self):
            pass

    api = FakeAPI()

    def scan(api_, player, **kw):
        api_.scan_calls += 1
        api_.pb["time"] = 8.5
        api_.pb["paused"] = True
        return ScanResult(3, [], 9., True, copy.deepcopy(EVENTS))

    return api, Backend(api, FakeSource, scan, lambda x: x, record,
                        lambda p: None)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class OneScanSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ac fix35 ")
        self.root = Path(self.tmp.name)
        self.ff, self.fp = media.tools()
        self.events = self.root / "events.json"
        self.events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}),
            encoding="utf-8")
        self.replay = self.root / "match.rofl"
        self.replay.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
        self.project = {"replay": str(self.replay),
                        "events_json": str(self.events),
                        "player_aliases": ["Owner"]}
        self.opts = {"scope": "first", "confirmed_same_replay": True,
                     "confirmed_exclusive": True,
                     "approved": {"BLUE": ALL_STYLES}}
        self.recorded = []

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, api, src, player, tpl, start, end, kills, raw,
               stop, progress, audio_factory):
        self.recorded.append((tpl.style, getattr(tpl, "third_yaw", 0.0)))
        if getattr(tpl, "third_yaw", 0.0) == 90.0 and \
                getattr(self, "fail_side", False):
            raise PlanError("synthetic side-angle failure")
        # Simulate the filming backend: playback runs and the
        # director writes a pose (which makes the sequence proxy
        # POST its keyframes), then pause.
        api.set_playback(paused=False, speed=1.0)
        api.set_render(selectionOffset={"x": 0., "y": 1., "z": 2.})
        api.set_playback(paused=True, speed=1.0)
        n = round((end - start) * 60)
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc=size=640x360:rate=60:duration={n/60}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", raw])
        wav = raw.with_suffix(".wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\0\0" * round((n / 60 + .1) * 48000))
        # cinema_top films on the manual top rig (mode="top",
        # third=False) -- the rig validate_take used to reject.
        rig = SimpleNamespace(
            mode="top" if tpl.style == "cinema_top" else "fps",
            fell_back=False, third=tpl.style != "cinema_top")
        return SimpleNamespace(
            rig=rig, duration=n / 60, cam_errors=0,
            qa_event_times=[(k.time - start, k.time - start + .42)
                            for k in kills],
            audio_path=wav, audio_offset=.04)

    def run_session(self, name):
        p = plan()
        p["capture_handoff"] = {"sync_anchors": {
            "match0": 0., "video0": 0., "match1": 8., "video1": 8.}}
        api, backend = _fake_backend(self.record)
        out_root = self.root / name
        out_root.mkdir()
        logs = []
        result = capture_shots_with_multiangle(
            self.project, p, self.opts, out_root, self.ff, self.fp,
            progress=logs.append, backend=backend)
        return api, out_root, result, logs

    def test_one_scan_all_cameras_top_take_filmed(self):
        api, out_root, result, logs = self.run_session("bundle")
        # One same-match scan, one HUD hide/restore for everything.
        self.assertEqual(api.scan_calls, 1)
        self.assertEqual(api.hud_hides, 1)
        self.assertEqual(api.hud_restores, 1)
        self.assertTrue(api.closed)
        # Normal take + five direction takes of shot-001.
        self.assertEqual(sorted(result["normal"]), ["shot-001"])
        takes = result["multiangle"]["takes"]["shot-001"]
        self.assertEqual([t["key"] for t in takes],
                         ["opposite", "low", "top", "side_lr", "rise"])
        self.assertEqual(result["multiangle"]["failures"], [])
        for take in takes:
            self.assertTrue((out_root / take["video"]).is_file())
        # 俯瞰 take passed validation on the top rig.
        top = [t for t in takes if t["key"] == "top"][0]
        self.assertEqual(top["qa"]["camera_style"], "cinema_top")
        # Trajectory sampled once for the shot (one seek to the
        # shot start), shared by all six takes.
        shot_start = result["normal"]["shot-001"]["qa"][
            "sequence_camera"]
        self.assertEqual(shot_start["mode"], "sequence")
        self.assertFalse(shot_start["trajectory_shared"])
        for take in takes:
            self.assertTrue(
                take["qa"]["sequence_camera"]["trajectory_shared"],
                take["key"])
        self.assertEqual(len(api.seek_calls), 1, api.seek_calls)
        # Every take posted one sequence; interior blends linear.
        self.assertEqual(len(api.sequences), 6)
        for sequence in api.sequences:
            blends = [k["blend"]
                      for k in sequence["cameraPosition"]]
            # fix60 direct-set first key: linear, not smoothStep.
            self.assertEqual(blends[0], "linear")
            self.assertEqual(blends[-1], "smoothStep")
            self.assertTrue(all(b == "linear" for b in blends[1:-1]))
        # Opposite take really is on the other side: normal camera
        # z-offset negative, opposite positive (target z = 0).
        def mid_z(sequence):
            keys = sequence["cameraPosition"]
            return keys[len(keys) // 2]["value"]["z"]
        self.assertLess(mid_z(api.sequences[0]), 0)
        self.assertGreater(mid_z(api.sequences[1]), 0)
        self.assertTrue(any("1回スキャン" in m for m in logs))

    def test_failed_direction_skipped_normal_kept(self):
        self.fail_side = True
        api, _root, result, _logs = self.run_session("bundle2")
        self.assertEqual(api.scan_calls, 1)
        self.assertIn("shot-001", result["normal"])
        keys = [t["key"]
                for t in result["multiangle"]["takes"]["shot-001"]]
        self.assertNotIn("side_lr", keys)
        self.assertIn("opposite", keys)
        failures = result["multiangle"]["failures"]
        self.assertEqual([f["key"] for f in failures], ["side_lr"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class ValidateTopTakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ac fix35 top ")
        self.root = Path(self.tmp.name)
        self.ff, self.fp = media.tools()
        self.raw = self.root / "shot-001-angle3-capture.mp4"
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=size=640x360:rate=60:duration=3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", self.raw])
        wav = self.raw.with_suffix(".wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\0\0" * round(3.1 * 48000))
        self.wav = wav

    def tearDown(self):
        self.tmp.cleanup()

    def take(self, rig):
        return SimpleNamespace(
            rig=rig, duration=3.0, cam_errors=0,
            qa_event_times=[(2.0, 2.42)],
            audio_path=self.wav, audio_offset=.04)

    def request(self, style):
        return SimpleNamespace(
            expected_frames=180, start=0.0,
            kills=[SimpleNamespace(time=2.0)],
            template=SimpleNamespace(style=style))

    def test_top_rig_accepted_for_cinema_top(self):
        rig = SimpleNamespace(mode="top", fell_back=False, third=False)
        info = validate_take(self.take(rig), self.raw,
                             self.request("cinema_top"),
                             self.ff, self.fp)
        self.assertEqual(info["frames"], 180)

    def test_top_rig_rejected_for_third_and_fallback(self):
        rig = SimpleNamespace(mode="top", fell_back=False, third=False)
        with self.assertRaises(PlanError):
            validate_take(self.take(rig), self.raw,
                          self.request("third"), self.ff, self.fp)
        rig = SimpleNamespace(mode="top", fell_back=True, third=False)
        with self.assertRaises(PlanError):
            validate_take(self.take(rig), self.raw,
                          self.request("cinema_top"), self.ff, self.fp)


if __name__ == "__main__":
    unittest.main()
