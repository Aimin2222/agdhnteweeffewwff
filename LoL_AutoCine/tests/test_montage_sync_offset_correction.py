"""Event-sync offset correction and one retake (2026-12-11 PC).

Shot-004 of 11 measured event sync +0.342s (expected 1.923s,
observed 2.264s) with filming itself fine and about +0.79s of
recorder overhead, but the old symmetric +/-0.10s bound stopped
it and the montage truncated to 3 shots.  The offset is known and
the renderer already seeks the filmed MP4 head by it
(capture_offset), so a correctable offset must be corrected and
used; only an offset correction cannot fix (beyond the spare
footage, beyond the 1.0s cap, negative, or per-event drift) earns
one retake of that shot, then truncation/stop as before.

Synthetic fixtures only (no real player names).
"""
import copy
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.scanner import ScanResult
from montage_studio import media
from montage_studio.capture_bridge import SCENE_STYLES, choose_scene_camera
from montage_studio.live_capture import (
    Backend, CaptureSyncOffsetError, capture_shots, validate_take)
from montage_studio.planner import (
    all_kill_scenes_dropped, truncate_plan)
from test_montage_studio_preview import EVENTS
from test_montage_truncate_export import FakeAPI, FakeSource, OPTS, hand_plan

FRAMES = 108  # 1.8s shot at 60fps
START = 100.0
KILL_TIME = 100.9  # expected event position 0.9s into the take


class ValidateTakeSyncCorrectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ff, cls.fp = media.tools()

    def make_raw(self, root, frames):
        raw = root / "shot-001-capture.mp4"
        media.call([self.ff, "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc=size=320x180:rate=60:duration={frames / 60}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-threads", "3", raw])
        wav = raw.with_suffix(".wav")
        with wave.open(str(wav), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(48000)
            writer.writeframes(b"\x00\x00" * 48000 * 4)
        return raw

    def take(self, root, duration, offsets):
        return SimpleNamespace(
            rig=SimpleNamespace(mode="fps", fell_back=False, third=True),
            cam_errors=0, duration=duration,
            qa_event_times=[(o, o + 0.42) for o in offsets],
            audio_path=root / "shot-001-capture.wav", audio_offset=0.05)

    def request(self, kill_times=(KILL_TIME,)):
        return SimpleNamespace(
            expected_frames=FRAMES, start=START,
            kills=[SimpleNamespace(time=t) for t in kill_times])

    def test_plus_0342_offset_corrected_and_logged(self):
        # The PC case: +0.342s sync offset, spare footage present
        # (+48 frames = 0.8s overhead).  Corrected, not truncated.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES + 48)
            log = []
            info = validate_take(
                self.take(root, 2.6, [0.9 + 0.342]), raw,
                self.request(), self.ff, self.fp, log.append)
            self.assertEqual(info["status"],
                             "PASS_CAPTURE_MEASUREMENT_ONLY")
            self.assertAlmostEqual(
                info["event_sync_correction_seconds"], 0.342, places=3)
            self.assertAlmostEqual(
                info["event_sync_residual_max_seconds"], 0.0, places=3)
            self.assertTrue(info["event_sync_corrected"])
            self.assertTrue(any("補正量0.342秒" in m for m in log))

    def test_offset_beyond_spare_footage_is_uncorrectable(self):
        # Same +0.342s but only 6 spare frames: seeking the head
        # would leave the shot short, so correction cannot fix it.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES + 6)
            with self.assertRaises(CaptureSyncOffsetError) as ctx:
                validate_take(self.take(root, 1.9, [0.9 + 0.342]), raw,
                              self.request(), self.ff, self.fp)
            self.assertIn("撮影イベント同期差HOLD", str(ctx.exception))
            self.assertIn("余裕", str(ctx.exception))

    def test_negative_offset_is_uncorrectable(self):
        # Footage ahead of plan: a head seek cannot add footage
        # before the file start.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES + 48)
            with self.assertRaises(CaptureSyncOffsetError):
                validate_take(self.take(root, 2.6, [0.9 - 0.3]), raw,
                              self.request(), self.ff, self.fp)

    def test_per_event_drift_is_uncorrectable(self):
        # Deltas +0.1/+0.5: mean correction 0.3 leaves 0.2s
        # residual per event, beyond the +/-0.10s tolerance.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES + 48)
            with self.assertRaises(CaptureSyncOffsetError) as ctx:
                validate_take(
                    self.take(root, 2.6, [0.9 + 0.1, 1.4 + 0.5]), raw,
                    self.request((KILL_TIME, START + 1.4)),
                    self.ff, self.fp)
            self.assertIn("残ります", str(ctx.exception))


class CaptureRetakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ff, cls.fp = media.tools()

    def _backend(self, record):
        api = FakeAPI()

        def scan(api_, player, **kw):
            api_.pb["time"] = 8.5
            return ScanResult(3, [], 9.0, True, copy.deepcopy(EVENTS))

        return Backend(api, FakeSource, scan, lambda x: x, record,
                       lambda p: None)

    def _project(self, root):
        replay = root / "match.rofl"
        replay.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
        events = root / "events.json"
        events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}),
            encoding="utf-8")
        return {"replay": str(replay), "events_json": str(events),
                "player_aliases": ["Owner"]}

    def _record(self, sync_offset=0.0, extra_frames=0):
        def record(api, src, player, tpl, start, end, kills,
                   raw, stop, progress, audio_factory):
            n = round((end - start) * 60) + extra_frames
            media.call([self.ff, "-y", "-v", "error", "-f", "lavfi",
                        "-i",
                        f"testsrc=size=640x360:rate=60:duration={n / 60}",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-threads", "3", raw])
            wav = raw.with_suffix(".wav")
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(48000)
                t = np.arange(round((n / 60 + .1) * 48000)) / 48000
                w.writeframes(
                    (.2 * np.sin(2 * np.pi * 680 * t) * 32767)
                    .astype("<i2").tobytes())
            return SimpleNamespace(
                rig=SimpleNamespace(mode="fps", fell_back=False,
                                    third=True),
                duration=n / 60, cam_errors=0,
                qa_event_times=[
                    (k.time - start + sync_offset,
                     k.time - start + sync_offset + .42)
                    for k in kills],
                audio_path=wav, audio_offset=.04)
        return record

    def test_correctable_offset_needs_no_retake(self):
        calls = []
        ok = self._record()
        shifted = self._record(sync_offset=0.342, extra_frames=48)

        def record(*args):
            calls.append(args[7].name)
            if args[7].name.startswith("shot-002"):
                return shifted(*args)
            return ok(*args)

        p = hand_plan()
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            results = capture_shots(
                self._project(root), p, OPTS, root, self.ff, self.fp,
                backend=self._backend(record), progress=log.append)
        self.assertEqual(sorted(results), ["shot-001", "shot-002"])
        self.assertEqual(calls.count("shot-002-capture.mp4"), 1)
        self.assertNotIn("truncation", p)
        self.assertTrue(any("補正量0.342秒" in m for m in log))
        self.assertAlmostEqual(
            results["shot-002"]["qa"]["event_sync_correction_seconds"],
            0.342, places=3)

    def test_uncorrectable_offset_retakes_once_then_succeeds(self):
        calls = []
        ok = self._record()
        bad = self._record(sync_offset=0.9)  # no spare: uncorrectable

        def record(*args):
            calls.append(args[7].name)
            if (args[7].name.startswith("shot-002")
                    and calls.count("shot-002-capture.mp4") == 1):
                return bad(*args)
            return ok(*args)

        p = hand_plan()
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            results = capture_shots(
                self._project(root), p, OPTS, root, self.ff, self.fp,
                backend=self._backend(record), progress=log.append)
        self.assertEqual(sorted(results), ["shot-001", "shot-002"])
        self.assertEqual(calls.count("shot-002-capture.mp4"), 2)
        self.assertNotIn("truncation", p)
        self.assertTrue(any("1回撮り直します" in m for m in log))

    def test_uncorrectable_offset_retake_failure_truncates(self):
        calls = []
        ok = self._record()
        bad = self._record(sync_offset=0.9)

        def record(*args):
            calls.append(args[7].name)
            if args[7].name.startswith("shot-002"):
                return bad(*args)
            return ok(*args)

        p = hand_plan()
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            results = capture_shots(
                self._project(root), p, OPTS, root, self.ff, self.fp,
                backend=self._backend(record), progress=log.append)
        # Exactly one retake (2 attempts), then truncate-and-export.
        self.assertEqual(calls.count("shot-002-capture.mp4"), 2)
        self.assertEqual(sorted(results), ["shot-001"])
        events = p["truncation"]["events"]
        self.assertEqual(events[0]["failed_shot_id"], "shot-002")
        self.assertIn("撮影イベント同期差HOLD", events[0]["reason"])


class AssistFramingAndTruncationWarningTests(unittest.TestCase):
    def test_assist_scene_camera_is_widened(self):
        style, params, reason = choose_scene_camera(
            ["assist"], 0.0, False, SCENE_STYLES)
        self.assertEqual(style, "third")
        # Pulled back and raised so killer+victim fit the frame.
        self.assertGreater(params["third_dist"], 950.0)
        self.assertGreater(params["third_elev"], 28.0)
        self.assertIn("画角", reason)
        # Kill scenes keep the Gallery framing untouched.
        _, kill_params, _ = choose_scene_camera(
            ["kill"], 0.0, False, SCENE_STYLES)
        self.assertNotIn("third_dist", kill_params)

    def test_all_kill_scenes_dropped_detection(self):
        shots = [
            {"shot_id": "shot-001", "output_end": 100,
             "events": [{"role": "assist"}]},
            {"shot_id": "shot-002", "output_end": 200,
             "events": [{"role": "kill"}]},
        ]
        self.assertTrue(all_kill_scenes_dropped(shots, 1))
        self.assertFalse(all_kill_scenes_dropped(shots, 2))
        plan = {"shots": copy.deepcopy(shots), "duration_frames": 200}
        truncate_plan(plan, 1, {"kind": "capture_failure",
                                "reason": "synthetic"})
        self.assertTrue(
            plan["truncation"]["events"][0]["all_kill_scenes_dropped"])


class KillSceneDroppedLogTests(unittest.TestCase):
    """Kept shot is assist-only, dropped shot held the kill scene:
    the truncation log must shout that no kill scene remains."""

    @classmethod
    def setUpClass(cls):
        cls.ff, cls.fp = media.tools()

    _backend = CaptureRetakeTests._backend
    _project = CaptureRetakeTests._project
    _record = CaptureRetakeTests._record

    def test_truncation_warns_when_all_kill_scenes_dropped(self):
        calls = []
        ok = self._record()
        bad = self._record(sync_offset=0.9)

        def record(*args):
            calls.append(args[7].name)
            if args[7].name.startswith("shot-002"):
                return bad(*args)
            return ok(*args)

        p = hand_plan()
        for event in p["shots"][0]["events"]:
            event["role"] = "assist"
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            results = capture_shots(
                self._project(root), p, OPTS, root, self.ff, self.fp,
                backend=self._backend(record), progress=log.append)
        self.assertEqual(sorted(results), ["shot-001"])
        self.assertTrue(
            p["truncation"]["events"][0]["all_kill_scenes_dropped"])
        self.assertTrue(any("キル場面が全部なくなります" in m
                            for m in log))


def _has_display():
    import os
    return bool(os.environ.get("DISPLAY"))


@unittest.skipUnless(_has_display(), "no display (run under xvfb-run)")
class PresetSceneScopeGuiTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio
        self._tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_preset_never_restores_assists(self):
        from montage_studio.oneclick import validate_preset_values
        studio = self.studio
        values = validate_preset_values({"include_assists": True})
        studio._apply_preset_values(values, analyze_music=False)
        # Default kill-only wins over the preset, visibly.
        self.assertFalse(studio.simple_include_assists.get())
        self.assertEqual(studio.simple_scene_scope.get(), "kill")
        self.assertEqual(studio.simple_scene_status.get(),
                         "現在：キルだけ")
        self.assertFalse(studio.dor_flow.include_assists)
        self.assertFalse(studio.replay_flow.include_assists)
        log_text = studio.log.get("1.0", "end")
        self.assertIn("既定の「キルだけ」に戻しました", log_text)

    def test_assist_selection_is_visibly_displayed(self):
        studio = self.studio
        studio.simple_scene_scope.set("kill_assist")
        studio._on_simple_scene_scope()
        self.assertIn("キル＋アシスト",
                      studio.simple_scene_status.get())


if __name__ == "__main__":
    unittest.main()
