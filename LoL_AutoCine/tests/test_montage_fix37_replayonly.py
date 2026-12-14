"""fix37 tests: replay-only montage version (Aimin 2026-12-12).

Synthetic data only.  Covers: the one-scan session filming
every normally-unfilmed shot as a tolerant "-replayonly" take
(one scan, failure recorded and skipped), produce() writing
normal + multi-angle + _replayonly versions with every shot
rendered from a 3D take, the recording fallback (with reason)
when a replay-only take is missing, the OFF paths, and the
checkbox / preset flag.

Run from this directory:
    python3 tests/test_montage_fix37_replayonly.py
    xvfb-run -a python3 tests/test_montage_fix37_replayonly.py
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
from montage_studio.desktop import project_from_fields
from montage_studio.live_capture import (
    Backend, capture_shots_with_multiangle)
from montage_studio.oneclick import validate_preset_values
from montage_studio.planner import PlanError
from montage_studio.production import _json_read, produce
from core.players import Player
from core.scanner import ScanResult
from test_montage_studio_preview import BEATS, EVENTS, plan, pulses

ALL_STYLES = ["lolnam_cinema", "third", "cinema_top"]


def _values(**over):
    values = {"recording": "/tmp/rec.mp4", "music": "/tmp/bgm.wav",
              "events_json": "/tmp/events.json", "aliases": "Owner",
              "music_start": "0", "input_mode": "both",
              "match0": "0", "video0": "0", "match1": "8", "video1": "8"}
    values.update(over)
    return values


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
        api_.scan_calls += 1
        api_.pb["time"] = 8.5
        return ScanResult(3, [], 9., True, copy.deepcopy(EVENTS))

    return api, Backend(api, FakeSource, scan, lambda x: x, record,
                        lambda p: None)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class CaptureReplayonlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ac fix37 cap ")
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
        # scope=first films shot-001 normally; shot-002 is the
        # normally-unfilmed shot the replay-only version needs.
        self.opts = {"scope": "first", "confirmed_same_replay": True,
                     "confirmed_exclusive": True,
                     "approved": {"BLUE": ALL_STYLES}}
        self.fail_late = False

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, api, src, player, tpl, start, end, kills, raw,
               stop, progress, audio_factory):
        if self.fail_late and start > 3.0:
            raise PlanError("synthetic replay-only take failure")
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

    def run_session(self, name):
        p = plan()
        self.assertEqual(len(p["shots"]), 2)
        p["capture_handoff"] = {"sync_anchors": {
            "match0": 0., "video0": 0., "match1": 8., "video1": 8.}}
        api, backend = _fake_backend(self.record)
        out_root = self.root / name
        out_root.mkdir()
        logs = []
        result = capture_shots_with_multiangle(
            self.project, p, self.opts, out_root, self.ff, self.fp,
            progress=logs.append, backend=backend,
            multiangle=False, replayonly=True)
        return api, out_root, result, logs

    def test_unfilmed_shot_filmed_in_same_session(self):
        api, out_root, result, logs = self.run_session("bundle")
        self.assertEqual(api.scan_calls, 1)
        self.assertTrue(api.closed)
        self.assertEqual(sorted(result["normal"]), ["shot-001"])
        self.assertEqual(result["multiangle"]["takes"], {})
        takes = result["replayonly"]["takes"]
        # fix38: every shot gets a dedicated closer replay-only
        # take, selected ones included.
        self.assertEqual(sorted(takes), ["shot-001", "shot-002"])
        self.assertEqual(takes["shot-002"]["video"],
                         "shot-002-replayonly-capture.mp4")
        self.assertTrue(
            (out_root / takes["shot-002"]["video"]).is_file())
        self.assertEqual(result["replayonly"]["failures"], [])
        self.assertEqual(
            result["replayonly"]["shots"]["shot-001"]["source"],
            "replayonly_take")
        self.assertEqual(
            result["replayonly"]["shots"]["shot-002"]["source"],
            "replayonly_take")
        # Camera work: lolnam cinema, descending push-in.
        self.assertEqual(
            result["replayonly"]["shots"]["shot-002"]["style"],
            "lolnam_cinema")
        self.assertEqual(takes["shot-002"]["qa"]["camera_style"],
                         "lolnam_cinema")
        self.assertTrue(any("1回スキャン" in m for m in logs))

    def test_failed_replayonly_take_recorded_normal_kept(self):
        self.fail_late = True
        api, _root, result, _logs = self.run_session("bundle2")
        self.assertEqual(api.scan_calls, 1)
        self.assertIn("shot-001", result["normal"])
        # fix38: shot-001 replay-only take succeeded; only the
        # late shot-002 take failed.
        self.assertEqual(sorted(result["replayonly"]["takes"]),
                         ["shot-001"])
        failures = result["replayonly"]["failures"]
        self.assertEqual([f["shot_id"] for f in failures],
                         ["shot-002"])
        self.assertIn("synthetic", failures[0]["reason"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class ProduceReplayonlyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac fix37 prod ")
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
        patcher = patch(
            "montage_studio.camera_diagnostics.measure_video_motion",
            return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.unified_kwargs = {}

    def _qa(self, style, frames):
        return {"status": "PASS_CAPTURE_MEASUREMENT_ONLY",
                "frames": frames, "fps": 60.0,
                "expected_frames": frames,
                "event_offset_seconds": [0.0],
                "event_sync_correction_seconds": 0.0,
                "event_sync_residual_max_seconds": 0.0,
                "native_audio_offset": 0.0, "camera_style": style}

    def _write_take(self, root, name, color, seconds):
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    f"color=c={color}:size=640x360:rate=60:"
                    f"duration={seconds}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    root / name])
        wav = (root / name).with_suffix(".wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\0\0" * round((seconds + .1) * 48000))

    def _fake_unified(self, project, plan_, opts, root, ffmpeg,
                      ffprobe, **kw):
        self.unified_kwargs = kw
        # shot-001: 180 frames normal take; shot-002: 270 frames
        # replay-only take (plan() shot lengths).
        self._write_take(root, "shot-001-capture.mp4", "red", 3)
        normal = {"shot-001": {
            "video": "shot-001-capture.mp4",
            "audio": "shot-001-capture.wav",
            "qa": self._qa("lolnam_cinema", 180)}}
        replayonly = {"takes": {}, "failures": [], "shots": {}}
        if kw.get("replayonly"):
            if getattr(self, "replayonly_fails", False):
                replayonly["failures"] = [{
                    "shot_id": "shot-002", "key": "replayonly",
                    "label": "リプレイのみ", "style": None,
                    "suffix": "-replayonly",
                    "reason": "synthetic filming failure"}]
            else:
                self._write_take(
                    root, "shot-002-replayonly-capture.mp4",
                    "blue", 4.5)
                replayonly["takes"]["shot-002"] = {
                    "video": "shot-002-replayonly-capture.mp4",
                    "audio": "shot-002-replayonly-capture.wav",
                    "qa": self._qa("third", 270)}
        return {"normal": normal,
                "multiangle": {"takes": {}, "failures": [],
                               "shots": {}},
                "replayonly": replayonly}

    def test_produce_writes_replayonly_version(self):
        out = self.root / "all.mp4"
        with patch.object(production, "capture_shots_with_multiangle",
                          side_effect=self._fake_unified) as unified:
            result = produce(dict(self.project), out, self.ff, self.fp,
                             capture=self.opts, preset="clean")
        unified.assert_called_once()
        self.assertTrue(self.unified_kwargs.get("replayonly"))
        # fix59: only multiangle + replayonly; no plain
        # normal mixed MP4, primary output is replayonly.
        self.assertFalse(out.exists())
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertTrue(Path(result["output"]).is_file())
        self.assertTrue(Path(result["replayonly_output"]).is_file())
        self.assertTrue(result["replayonly_output"].endswith(
            "all_replayonly.mp4"))
        self.assertIsNone(result["replayonly_error"])
        manifest = _json_read(result["replayonly_manifest"])
        diag = manifest["plan"]["replayonly"]
        self.assertEqual(diag["status"], "ready")
        self.assertEqual(diag["filmed_shots"], 2)
        self.assertEqual(diag["recording_fallback_shots"], [])
        self.assertEqual(diag["shots"]["shot-001"]["source"],
                         "normal_take")
        self.assertEqual(diag["shots"]["shot-002"]["source"],
                         "replayonly_take")
        # Every segment rendered from the 3D take alone: no
        # cutaway switching back to the recording.
        self.assertTrue(all(row["cutaway_ranges"] == []
                            for row in manifest["segments"]))
        self.assertEqual(sorted(manifest["captures"]),
                         ["shot-001", "shot-002"])
        self.assertEqual(result["replayonly_qa"]["replayonly"]
                         ["status"], "ready")
        # Look: unified grade + glow on every shot (haze cut fix46).
        for style in manifest["styles"].values():
            pres = style["presentation"]
            self.assertEqual(pres["grade"]["name"], "unified")
            self.assertGreaterEqual(pres["glow"]["base"], 0.05)
            self.assertEqual(pres["glow"]["haze"], 0.15)
        self.assertTrue(
            all(result["replayonly_qa"]["checks"].values()))
        beside = Path(result["replayonly_output"]).with_name(
            "all_replayonly.camera-diagnostics.json")
        report = _json_read(beside)
        self.assertEqual(report["replayonly"]["status"], "ready")

    def test_missing_take_falls_back_to_recording_with_reason(self):
        self.replayonly_fails = True
        out = self.root / "fallback.mp4"
        logs = []
        with patch.object(production, "capture_shots_with_multiangle",
                          side_effect=self._fake_unified):
            result = produce(dict(self.project), out, self.ff, self.fp,
                             capture=self.opts, preset="clean",
                             progress=logs.append)
        self.assertFalse(out.exists())  # fix59: no normal MP4
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertTrue(Path(result["output"]).is_file())
        self.assertTrue(Path(result["replayonly_output"]).is_file())
        manifest = _json_read(result["replayonly_manifest"])
        diag = manifest["plan"]["replayonly"]
        self.assertEqual(diag["status"],
                         "ready_with_recording_fallback")
        self.assertEqual(diag["recording_fallback_shots"],
                         ["shot-002"])
        self.assertIn("synthetic",
                      diag["shots"]["shot-002"]["reason"])
        self.assertTrue(any("リプレイのみ版" in m for m in logs))

    def test_replayonly_off_never_films_extra(self):
        # fix59: in combined filming the two versions cannot
        # be turned off; "off" now means no filming at all
        # (single recording version, extra never filmed).
        out = self.root / "off.mp4"
        with patch.object(production,
                             "capture_shots_with_multiangle") as extra:
            result = produce(
                dict(self.project, multiangle=False,
                     replayonly=False),
                out, self.ff, self.fp, preset="clean")
        extra.assert_not_called()
        self.assertTrue(Path(result["output"]).is_file())
        self.assertIsNone(result["replayonly_output"])
        self.assertFalse((self.root / "off_replayonly.mp4").exists())

    def test_multiangle_off_replayonly_still_films(self):
        out = self.root / "replay-only-extra.mp4"
        with patch.object(production, "capture_shots_with_multiangle",
                          side_effect=self._fake_unified):
            result = produce(dict(self.project, multiangle=False),
                             out, self.ff, self.fp,
                             capture=self.opts, preset="clean")
        # fix59: multiangle checkbox off no longer stops the
        # multiangle version in combined filming (forced on);
        # with no extra takes it simply produces no file.
        self.assertTrue(self.unified_kwargs.get("multiangle"))
        self.assertTrue(self.unified_kwargs.get("replayonly"))
        self.assertIsNone(result["multiangle_output"])
        self.assertTrue(Path(result["replayonly_output"]).is_file())


class DesktopFlagTests(unittest.TestCase):
    def test_project_from_fields_default_on(self):
        self.assertTrue(project_from_fields(_values())["replayonly"])
        self.assertFalse(project_from_fields(
            _values(replayonly=False))["replayonly"])
        with self.assertRaises(ValueError):
            project_from_fields(_values(replayonly="yes"))

    def test_preset_default_and_roundtrip(self):
        self.assertTrue(validate_preset_values({})["replayonly"])
        self.assertFalse(validate_preset_values(
            {"replayonly": False})["replayonly"])
        with self.assertRaises(ValueError):
            validate_preset_values({"replayonly": "yes"})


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
                self.assertTrue(studio.replayonly.get())
                texts = []

                def walk(widget):
                    try:
                        texts.append(str(widget.cget("text")))
                    except Exception:
                        pass
                    for child in widget.winfo_children():
                        walk(child)

                walk(root)
                self.assertIn("リプレイのみ版も作る", texts)
                studio.replayonly.set(False)
                values = validate_preset_values(
                    studio._collect_preset_values())
                self.assertFalse(values["replayonly"])
                studio.replayonly.set(True)
                studio._apply_preset_values(values, analyze_music=False)
                self.assertFalse(studio.replayonly.get())
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
