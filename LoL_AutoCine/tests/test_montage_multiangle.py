"""Multi-angle montage tests (Aimin 2026-12-12).

Synthetic data only.  Covers: extra-angle selection (duplicate
style dropped, approved filter, max 3), slice_windows tiling /
kill-window protection / rotation, composite_take with real
FFmpeg (fixed frame size, exact duration, head offsets),
bind_capture_arguments angle override validation, the tolerant
extra-angle filming session with a fake backend (one angle
fails, the rest film; session failure is recorded, not raised),
produce() writing both the normal and the _multiangle version,
all-angles-failed still succeeding normally, the checkbox
default OFF path, and preset save/restore of the flag.

Run from this directory:
    python3 tests/test_montage_multiangle.py
    xvfb-run -a python3 tests/test_montage_multiangle.py  (GUI part)
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio import media, production
from montage_studio.capture_bridge import bind_capture_arguments
from montage_studio.desktop import project_from_fields
from montage_studio.live_capture import Backend, capture_multiangle_shots
from montage_studio.multiangle import (composite_take, extra_angles,
                                       slice_windows)
from montage_studio.oneclick import validate_preset_values
from montage_studio.planner import PlanError
from montage_studio.production import _json_read, produce
from core.players import Player
from core.scanner import ScanResult
from test_montage_studio_preview import BEATS, EVENTS, SYNC, plan, pulses

ALL_STYLES = ["lolnam_cinema", "third", "cinema_top"]


def _values(**over):
    values = {"recording": "/tmp/rec.mp4", "music": "/tmp/bgm.wav",
              "events_json": "/tmp/events.json", "aliases": "Owner",
              "music_start": "0", "input_mode": "both",
              "match0": "0", "video0": "0", "match1": "8", "video1": "8"}
    values.update(over)
    return values


class ExtraAnglesTests(unittest.TestCase):
    def test_duplicate_plain_style_dropped_variants_kept(self):
        # Direction takes (2026-12-12): opposite side first, then
        # low, top -- genuinely different directions.
        # fix59: extra angles 5 -> 3 (speed).
        expected = ["opposite", "low", "top"]
        for style in ("lolnam_cinema", "third", "cinema_top"):
            keys = [a["key"] for a in extra_angles(style)]
            self.assertEqual(keys, expected)

    def test_approved_filter_and_limit(self):
        angles = extra_angles("lolnam_cinema", ["third"])
        self.assertEqual([a["key"] for a in angles],
                         ["low", "side_lr", "side_rl"])  # fix59: 3
        self.assertEqual(extra_angles("third", []), [])
        self.assertLessEqual(len(extra_angles(None)), 3)  # fix59

    def test_params_are_copies(self):
        angles = extra_angles("third")
        angles[1]["params"]["motion_arc"] = 99
        self.assertEqual(extra_angles("third")[1]["params"]["motion_arc"],
                         4.0)


class SliceWindowsTests(unittest.TestCase):
    def assert_tiles(self, windows, duration):
        self.assertEqual(windows[0]["start"], 0.0)
        self.assertAlmostEqual(windows[-1]["end"], duration)
        for prev, nxt in zip(windows, windows[1:]):
            self.assertAlmostEqual(prev["end"], nxt["start"])
            self.assertLess(prev["start"], prev["end"])

    def test_kill_window_is_normal_take(self):
        windows = slice_windows(3.0, [2.0], 4)
        self.assert_tiles(windows, 3.0)
        kill = [w for w in windows if w["start"] <= 2.0 < w["end"]]
        self.assertEqual(kill[0]["angle"], 0)
        # +-0.6s around the kill stays on the normal take.
        for t in (1.4, 1.8, 2.0, 2.59):
            w = [w for w in windows if w["start"] <= t < w["end"]][0]
            self.assertEqual(w["angle"], 0, t)
        # Extra angles appear outside the kill window, in order.
        extras = [w["angle"] for w in windows if w["angle"]]
        self.assertEqual(extras, sorted(extras))
        self.assertTrue(extras)

    def test_rotation_long_shot(self):
        windows = slice_windows(9.0, [4.5], 4)
        self.assert_tiles(windows, 9.0)
        angles = [w["angle"] for w in windows]
        self.assertIn(1, angles)
        self.assertIn(2, angles)
        self.assertIn(3, angles)
        kill = [w for w in windows if w["start"] <= 4.5 < w["end"]][0]
        self.assertEqual(kill["angle"], 0)

    def test_no_kill_and_single_angle(self):
        windows = slice_windows(4.2, [], 3)
        self.assert_tiles(windows, 4.2)
        self.assertEqual({w["angle"] for w in windows}, {0, 1, 2})
        self.assertEqual(slice_windows(2.5, [1.0], 1),
                         [{"start": 0.0, "end": 2.5, "angle": 0}])

    def test_overlapping_kills_merge(self):
        windows = slice_windows(6.0, [2.0, 2.5, 5.9], 2)
        self.assert_tiles(windows, 6.0)
        for t in (2.0, 2.5, 5.9):
            w = [w for w in windows if w["start"] <= t < w["end"]][0]
            self.assertEqual(w["angle"], 0)

    def test_invalid(self):
        for args in ((0, [], 2), (-1, [], 2), (3, [], 0),
                     (float("nan"), [], 2)):
            with self.subTest(args=args), self.assertRaises(PlanError):
                slice_windows(*args)


class BindAngleTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.events = copy.deepcopy(EVENTS)
        self.scan = ScanResult(3, [], 9., True, copy.deepcopy(EVENTS))
        self.player = Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                             selection_name="Ahri")

    def bind(self, approved, **overrides):
        opts = dict(sync=SYNC, source_events=self.events, scan=self.scan,
                    player=self.player, aliases=["Owner"],
                    approved=approved, same_replay_confirmed=True)
        opts.update(overrides)
        return bind_capture_arguments(self.plan["shots"][0], **opts)

    def test_angle_style_and_params_applied(self):
        args = self.bind({"BLUE": ALL_STYLES}, angle_style="third",
                         angle_params={"third_dist": 850.0,
                                       "third_elev": 18.0})
        self.assertEqual(args.style, "third")
        self.assertEqual(args.template.style, "third")
        self.assertEqual(args.template.third_dist, 850.0)
        self.assertEqual(args.template.third_elev, 18.0)
        self.assertIn("複数視点", args.camera_reason)

    def test_reverse_orbit_sign_kept_and_capped(self):
        args = self.bind({"BLUE": ALL_STYLES},
                         angle_style="lolnam_cinema",
                         angle_params={"motion_arc": -8.0})
        self.assertLess(args.template.motion_arc, 0)
        # 3.0s shot: angular cap 2.5deg/s -> |arc| <= 3.75.
        self.assertGreaterEqual(args.template.motion_arc, -3.75)

    def test_unapproved_or_unknown_angle_refused(self):
        with self.assertRaises(PlanError):
            self.bind({"BLUE": ["third"]}, angle_style="cinema_top")
        with self.assertRaises(PlanError):
            self.bind({"BLUE": ALL_STYLES}, angle_style="third_cinema")
        with self.assertRaises(PlanError):
            self.bind({"BLUE": ALL_STYLES}, angle_style="third",
                      angle_params={"path": "/tmp/x"})
        with self.assertRaises(PlanError):
            self.bind({"BLUE": ALL_STYLES}, angle_style="third",
                      angle_params={"third_dist": 10.0})


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class CompositeTakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac multiangle ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        # Three takes of the same 3s shot, different sizes/colors.
        cls.takes = []
        for name, color, size in (("a0", "red", "640x360"),
                                  ("a1", "green", "320x240"),
                                  ("a2", "blue", "1280x720")):
            path = cls.root / f"{name}.mp4"
            media.call([cls.ff, "-v", "error", "-f", "lavfi", "-i",
                        f"color=c={color}:size={size}:rate=60:duration=3",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", path])
            cls.takes.append(path)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def pixel(self, path, t):
        raw = media.call([self.ff, "-v", "error", "-ss", str(t), "-i",
                          path, "-frames:v", "1", "-vf", "scale=1:1",
                          "-pix_fmt", "rgb24", "-f", "rawvideo",
                          "-"]).stdout
        return tuple(raw[:3])

    def dominant(self, path, t):
        r, g, b = self.pixel(path, t)
        return "rgb"[int(np.argmax([r, g, b]))]

    def test_composite_windows_size_and_duration(self):
        windows = slice_windows(3.0, [2.0], 3)
        out = self.root / "composite.mp4"
        result = composite_take(self.ff, self.takes, windows, out)
        self.assertEqual(result["frames"], 180)
        info = media.probe(out, self.fp, count=True)
        video = media.stream(info, "video")
        self.assertEqual((video["width"], video["height"]), (1920, 1080))
        self.assertEqual(int(video["nb_read_frames"]), 180)
        # Window layout: angle1, kill window angle0, angle2.
        self.assertEqual(self.dominant(out, 0.7), "g")
        self.assertEqual(self.dominant(out, 2.0), "r")
        self.assertEqual(self.dominant(out, 2.8), "b")

    def test_head_offset_shifts_take(self):
        # Angle 1 take starts with 0.5s of yellow head overhead.
        head = self.root / "head.mp4"
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    "color=c=yellow:size=640x360:rate=60:duration=0.5",
                    "-f", "lavfi", "-i",
                    "color=c=green:size=640x360:rate=60:duration=3",
                    "-filter_complex", "[0][1]concat=n=2:v=1:a=0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", head])
        windows = slice_windows(3.0, [2.0], 2)
        out = self.root / "composite-offset.mp4"
        composite_take(self.ff, [self.takes[0], head], windows, out,
                       offsets=[0.0, 0.5])
        self.assertEqual(self.dominant(out, 0.2), "g")

    def test_missing_take_refused_no_partial_output(self):
        out = self.root / "never.mp4"
        with self.assertRaises(PlanError):
            composite_take(self.ff, [self.root / "missing.mp4"],
                           slice_windows(1.0, [], 1), out)
        self.assertFalse(out.exists())


def _fake_backend(test, record):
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

        def playback(self):
            return copy.deepcopy(self.pb)

        def render(self):
            return copy.deepcopy(self.state)

        def set_playback(self, **values):
            self.pb.update(values)

        def set_render(self, **values):
            self.state.update(values)

        def seek(self, time):
            self.pb["time"] = time
            return time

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
        api_.pb["time"] = 8.5
        return ScanResult(3, [], 9., True, copy.deepcopy(EVENTS))

    return api, Backend(api, FakeSource, scan, lambda x: x, record,
                        lambda p: None)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class CaptureMultiangleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ac multi cap ")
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
        self.normal = {"shot-001": {
            "video": "shot-001-capture.mp4",
            "audio": "shot-001-capture.wav",
            "qa": {"camera_style": "lolnam_cinema"}}}

    def tearDown(self):
        self.tmp.cleanup()

    def record_ok(self, api, src, player, tpl, start, end, kills, raw,
                  stop, progress, audio_factory):
        if tpl.style == "cinema_top":
            raise PlanError("synthetic top-angle failure")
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
        return SimpleNamespace(
            rig=SimpleNamespace(mode="fps", fell_back=False, third=True),
            duration=n / 60, cam_errors=0,
            qa_event_times=[(k.time - start, k.time - start + .42)
                            for k in kills],
            audio_path=wav, audio_offset=.04)

    def test_failed_angle_skipped_others_filmed(self):
        p = plan()
        p["capture_handoff"] = {"sync_anchors": {
            "match0": 0., "video0": 0., "match1": 8., "video1": 8.}}
        api, backend = _fake_backend(self, self.record_ok)
        out_root = self.root / "bundle"
        out_root.mkdir()
        result = capture_multiangle_shots(
            self.project, p, self.opts, out_root, self.ff, self.fp,
            normal_captures=self.normal, backend=backend)
        takes = result["takes"]["shot-001"]
        # Direction takes planned; the top (俯瞰) take failed.
        self.assertEqual([t["label"] for t in takes],
                         ["反対側", "低角度寄り", "左から右へ",
                          "下から上へ"])
        self.assertEqual(len(result["failures"]), 1)
        self.assertEqual(result["failures"][0]["label"], "俯瞰")
        for take in takes:
            self.assertTrue((out_root / take["video"]).is_file())
            self.assertIn("-angle", take["video"])
            self.assertEqual(take["qa"]["camera_style"], take["style"])
        self.assertTrue(api.closed)

    def test_session_failure_recorded_not_raised(self):
        p = plan()
        p["capture_handoff"] = {"sync_anchors": {
            "match0": 0., "video0": 0., "match1": 8., "video1": 8.}}

        def dead_record(*a, **kw):
            raise AssertionError("must not record")

        api, backend = _fake_backend(self, dead_record)
        backend = Backend(api, backend.source_factory,
                          lambda *a, **kw: (_ for _ in ()).throw(
                              PlanError("synthetic scan failure")),
                          lambda x: x, dead_record, lambda p_: None)
        out_root = self.root / "bundle2"
        out_root.mkdir()
        result = capture_multiangle_shots(
            self.project, p, self.opts, out_root, self.ff, self.fp,
            normal_captures=self.normal, backend=backend)
        self.assertEqual(result["takes"], {})
        self.assertTrue(result["failures"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class ProduceMultiangleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac multi prod ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        cls.music = cls.root / "music.wav"
        cls.events = cls.root / "events.json"
        media.call([cls.ff, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i",
                    "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-threads", "3", "-c:a", "aac", "-shortest", cls.video])
        with wave.open(str(cls.music), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes((pulses(48000) * 32767).astype("<i2").tobytes())
        cls.events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}),
            encoding="utf-8")
        cls.replay = cls.root / "match.rofl"
        cls.replay.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
        cls.project = {"schema": "AC_MONTAGE_PROJECT_V1",
                       "recording": str(cls.video),
                       "music": str(cls.music),
                       "events_json": str(cls.events),
                       "replay": str(cls.replay),
                       "player_aliases": ["Owner"],
                       "sync": dict(match0=0, video0=0, match1=8, video1=8),
                       "beats": BEATS, "music_duration": 10,
                       "encoder_policy": "cpu"}
        cls.opts = {"scope": "first", "confirmed_same_replay": True,
                    "confirmed_exclusive": True,
                    "approved": {"BLUE": ALL_STYLES}}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        # The diagnostics motion measurement (per-frame FFT) is
        # covered by its own tests; stub it here so these
        # end-to-end renders stay fast.  The multi-angle record
        # in the diagnostics JSON is still written and checked.
        patcher = patch(
            "montage_studio.camera_diagnostics.measure_video_motion",
            return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _qa(self, style):
        return {"status": "PASS_CAPTURE_MEASUREMENT_ONLY", "frames": 180,
                "fps": 60.0, "expected_frames": 180,
                "event_offset_seconds": [0.0],
                "event_sync_correction_seconds": 0.0,
                "event_sync_residual_max_seconds": 0.0,
                "native_audio_offset": 0.0, "camera_style": style}

    def _write_take(self, root, name, color):
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    f"color=c={color}:size=640x360:rate=60:duration=3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    root / name])
        wav = (root / name).with_suffix(".wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\0\0" * round(3.1 * 48000))

    def _fake_normal(self, project, plan_, opts, root, ffmpeg, ffprobe,
                     **kw):
        self._write_take(root, "shot-001-capture.mp4", "red")
        return {"shot-001": {"video": "shot-001-capture.mp4",
                             "audio": "shot-001-capture.wav",
                             "qa": self._qa("lolnam_cinema")}}

    def _fake_unified(self, project, plan_, opts, root, ffmpeg, ffprobe,
                      **kw):
        normal = self._fake_normal(project, plan_, opts, root, ffmpeg,
                                   ffprobe)
        # fix59: combined filming also makes the replayonly
        # version; give it a dedicated take like fix59 tests.
        self._write_take(root, "shot-001-replayonly-capture.mp4",
                         "yellow")
        return {"normal": normal,
                "multiangle": self._fake_extra(
                    project, plan_, opts, root, ffmpeg, ffprobe,
                    normal_captures=normal),
                "replayonly": {
                    "takes": {"shot-001": {
                        "video": "shot-001-replayonly-capture.mp4",
                        "audio": "shot-001-replayonly-capture.wav",
                        "qa": self._qa("lolnam_cinema")}},
                    "failures": []}}

    def _fake_extra(self, project, plan_, opts, root, ffmpeg, ffprobe,
                    *, normal_captures, **kw):
        takes = []
        for index, (key, label, style, color) in enumerate((
                ("top", "俯瞰", "cinema_top", "green"),
                ("third", "三人称", "third", "blue")), 1):
            name = f"shot-001-angle{index}-capture.mp4"
            self._write_take(root, name, color)
            takes.append({"angle_index": index, "key": key,
                          "label": label, "style": style, "params": {},
                          "video": name,
                          "audio": name.replace(".mp4", ".wav"),
                          "qa": self._qa(style)})
        return {"takes": {"shot-001": takes}, "failures": [],
                "shots": {"shot-001": {"normal_style": "lolnam_cinema",
                                       "angles": []}}}

    def test_produce_writes_both_versions(self):
        out = self.root / "both.mp4"
        with patch.object(production, "capture_shots_with_multiangle",
                          side_effect=self._fake_unified) as unified:
            result = produce(dict(self.project, multiangle=True), out,
                             self.ff, self.fp,
                             capture=self.opts, preset="clean")
        unified.assert_called_once()
        # fix59: only multiangle + replayonly; no plain
        # normal mixed MP4, primary output is replayonly.
        self.assertFalse(out.exists())
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertTrue(Path(result["output"]).is_file())
        self.assertTrue(Path(result["multiangle_output"]).is_file())
        self.assertTrue(result["multiangle_output"].endswith(
            "both_multiangle.mp4"))
        self.assertIsNone(result["multiangle_error"])
        manifest = _json_read(result["multiangle_manifest"])
        diag = manifest["plan"]["multiangle"]
        self.assertEqual(diag["status"], "ready")
        shot_diag = diag["shots"]["shot-001"]
        self.assertEqual([a["label"] for a in shot_diag["angles_filmed"]],
                         ["俯瞰", "三人称"])
        self.assertTrue(shot_diag["windows"])
        kill = [w for w in shot_diag["windows"]
                if w["start"] <= 2.0 < w["end"]][0]
        self.assertEqual(kill["angle"], 0)
        # Diagnostics JSON beside the multi-angle MP4 carries it too.
        beside = Path(result["multiangle_output"]).with_name(
            "both_multiangle.camera-diagnostics.json")
        report = _json_read(beside)
        self.assertEqual(report["multiangle"]["status"], "ready")
        self.assertTrue(all(result["multiangle_qa"]["checks"].values()))

    def test_all_angles_failed_replayonly_still_succeeds(self):
        out = self.root / "normal-only.mp4"

        def unified_fail(project, plan_, opts, root, ffmpeg, ffprobe,
                         **kw):
            normal = self._fake_normal(project, plan_, opts, root,
                                       ffmpeg, ffprobe)
            self._write_take(root, "shot-001-replayonly-capture.mp4",
                             "yellow")
            return {"normal": normal,
                    "replayonly": {
                        "takes": {"shot-001": {
                            "video": "shot-001-replayonly-capture.mp4",
                            "audio": "shot-001-replayonly-capture.wav",
                            "qa": self._qa("lolnam_cinema")}},
                        "failures": []},
                    "multiangle": {"takes": {}, "shots": {},
                                   "failures": [{
                                       "shot_id": None, "key": None,
                                       "label": None, "style": None,
                                       "suffix": "",
                                       "reason": "synthetic failure"}]}}

        logs = []
        with patch.object(production, "capture_shots_with_multiangle",
                          side_effect=unified_fail):
            result = produce(dict(self.project, multiangle=True), out,
                             self.ff, self.fp,
                             capture=self.opts, preset="clean",
                             progress=logs.append)
        # fix59: no normal bundle; replayonly is primary and
        # still succeeds when every extra angle failed.
        self.assertFalse(out.exists())
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertTrue(Path(result["output"]).is_file())
        self.assertIsNone(result["multiangle_output"])
        self.assertTrue(result["multiangle_error"])
        self.assertFalse((self.root / "normal-only_multiangle.mp4")
                         .exists())
        self.assertTrue(any("複数視点" in m for m in logs))

    def test_multiangle_off_never_films_extra(self):
        # fix59: in combined filming the two versions cannot
        # be turned off; "off" now means no filming at all
        # (single recording version, extra never filmed).
        out = self.root / "off.mp4"
        with patch.object(production,
                             "capture_shots_with_multiangle") as extra:
            result = produce(dict(self.project, multiangle=False,
                                  replayonly=False), out,
                             self.ff, self.fp, preset="clean")
        extra.assert_not_called()
        self.assertTrue(Path(result["output"]).is_file())
        self.assertIsNone(result["multiangle_output"])
        self.assertFalse((self.root / "off_multiangle.mp4").exists())


class DesktopFlagTests(unittest.TestCase):
    def test_project_from_fields_default_on_fix53(self):
        self.assertTrue(project_from_fields(_values())["multiangle"])
        self.assertTrue(project_from_fields(
            _values(multiangle=True))["multiangle"])
        self.assertFalse(project_from_fields(
            _values(multiangle=False))["multiangle"])
        with self.assertRaises(ValueError):
            project_from_fields(_values(multiangle="yes"))

    def test_preset_default_and_roundtrip(self):
        self.assertTrue(validate_preset_values({})["multiangle"])  # fix53 default ON (3 versions)
        self.assertTrue(validate_preset_values(
            {"multiangle": True})["multiangle"])  # explicit saved ON kept
        self.assertFalse(validate_preset_values(
            {"multiangle": False})["multiangle"])
        with self.assertRaises(ValueError):
            validate_preset_values({"multiangle": "yes"})


def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _has_display()


@unittest.skipUnless(HAS_DISPLAY, "no display (run under xvfb-run)")
class GuiCheckboxTests(unittest.TestCase):
    def test_checkbox_default_on_and_preset_restore(self):
        import tkinter as tk
        from montage_studio.desktop import Studio
        root = tk.Tk()
        try:
            with tempfile.TemporaryDirectory() as td:
                studio = Studio(root, projects_dir=td)
                root.update_idletasks()
                self.assertTrue(studio.multiangle.get())  # fix53 default ON
                texts = []

                def walk(widget):
                    try:
                        texts.append(str(widget.cget("text")))
                    except Exception:
                        pass
                    for child in widget.winfo_children():
                        walk(child)

                walk(root)
                self.assertIn("複数視点版も作る（テスト）", texts)
                studio.multiangle.set(False)
                values = validate_preset_values(
                    studio._collect_preset_values())
                self.assertFalse(values["multiangle"])
                studio.multiangle.set(True)
                studio._apply_preset_values(values, analyze_music=False)
                self.assertFalse(studio.multiangle.get())
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
