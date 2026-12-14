"""fix59 Part B+C+D(3,4,5) tests.

B: kill text abolished (auto presentation creates none, produce
   forces callout off and strips styles, diagnostics record it).
C: combined filming produces ONLY multiangle + replayonly (no
   normal mixed bundle, no plain <stem>.mp4; primary output is
   the replayonly version).  Recording-only keeps its single
   version.  Music-only remake re-makes only the two versions.
D3: phase timers in qa / result / versions.json.
D4: segment workers default 3, NVENC-capped at 3.
D5: recording crop zoom 1.0 (original framing size).

Run from this directory:
    python3 tests/test_montage_fix59_versions.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio import media, production
from montage_studio.planner import PlanError
from montage_studio.presentation import (PRESENTATION_INTENSITY,
                                        build_presentation)
from montage_studio.production import (_callout_diag, _json_read,
                                       _segment_workers,
                                       _strip_callout_style,
                                       _version_mode, produce)
from montage_studio.production_render import (RECORDING_CROP_ZOOM,
                                              recording_crop_filter)
from test_montage_studio_preview import BEATS, EVENTS, pulses

ALL_STYLES = ["lolnam_cinema", "third", "cinema_top"]


class UnitTests(unittest.TestCase):
    def test_workers_default_three_nvenc_capped(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_segment_workers(8), 3)
            self.assertEqual(_segment_workers(8, "h264_nvenc"), 3)
            self.assertEqual(_segment_workers(8, "libx264"), 3)
            self.assertEqual(_segment_workers(1, "h264_nvenc"), 1)
        with patch.dict(os.environ,
                        {"MONTAGE_SEGMENT_WORKERS": "99"}):
            # NVENC session cap wins over the env override.
            self.assertEqual(_segment_workers(8, "h264_nvenc"), 3)
            self.assertEqual(_segment_workers(8, "libx264"), 4)
        with patch.dict(os.environ,
                        {"MONTAGE_SEGMENT_WORKERS": "1"}):
            self.assertEqual(_segment_workers(8, "h264_nvenc"), 1)
        with patch.dict(os.environ,
                        {"MONTAGE_SEGMENT_WORKERS": "junk"}):
            self.assertEqual(_segment_workers(8), 3)

    def test_recording_crop_removed(self):
        self.assertEqual(RECORDING_CROP_ZOOM, 1.0)
        shot = {"shot_id": "shot-001", "events": []}
        self.assertEqual(recording_crop_filter(shot, (1920, 1080)), "")
        self.assertEqual(
            recording_crop_filter(shot, (1080, 1920), "9:16"), "")

    def test_presentation_never_creates_callout(self):
        self.assertEqual(PRESENTATION_INTENSITY["callout"], 0.0)
        shot = {"shot_id": "shot-001", "output_start": 0,
                "output_end": 180, "anchor_output": 120,
                "events": [{"role": "kill", "output_frame": 120}]}
        row = {"tier": "hot", "energy": 0.9, "index": 0,
               "bpm": 150, "is_final": True, "multi_kill": True}
        pres = build_presentation(shot, row, callout_scale=1.4)
        self.assertNotIn("callout", pres)
        self.assertNotIn(
            "callout", pres.get("selection", {}).get("chosen", []))

    def test_strip_callout_style(self):
        style = {"style": "clean", "callout": True,
                 "presentation": {
                     "callout": {"scale": 1.0},
                     "selection": {"chosen": ["callout", "slow"],
                                   "dropped": ["callout"]}}}
        out = _strip_callout_style(style)
        self.assertNotIn("callout", out)
        self.assertNotIn("callout", out["presentation"])
        self.assertEqual(
            out["presentation"]["selection"]["chosen"], ["slow"])
        self.assertEqual(_callout_diag()["enabled"], False)
        self.assertEqual(_callout_diag()["status"],
                         "disabled_fix59")

    def test_version_mode(self):
        filming = {"scope": "first"}
        self.assertEqual(_version_mode({}, filming), "two_versions")
        self.assertEqual(
            _version_mode({"input_mode": "replay_only"}, filming),
            "replay_only_input")
        self.assertEqual(_version_mode({}, None), "single")
        self.assertEqual(
            _version_mode({"input_mode": "recording_only"}, None),
            "single")
        self.assertEqual(
            _version_mode({}, {"scope": "scan"}), "single")

    def test_desktop_callout_checkbox_disabled_off(self):
        src = (Path(__file__).resolve().parent.parent
               / "montage_studio" / "desktop.py").read_text(
                   encoding="utf-8")
        self.assertIn('text="キル表示（廃止）"', src)
        self.assertIn("self.effects_callout=tk.BooleanVar(value=False)",
                      src)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class ProduceTwoVersionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac fix59 ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        cls.music = cls.root / "music.wav"
        cls.music2 = cls.root / "music2.wav"
        cls.events = cls.root / "events.json"
        media.call([cls.ff, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i",
                    "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-threads", "3", "-c:a", "aac", "-shortest",
                    cls.video])
        for path, scale in ((cls.music, 32767), (cls.music2, 20000)):
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes(
                    (pulses(48000) * scale).astype("<i2").tobytes())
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
                       "sync": dict(match0=0, video0=0,
                                    match1=8, video1=8),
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

    def _qa(self, style):
        return {"status": "PASS_CAPTURE_MEASUREMENT_ONLY",
                "frames": 180, "fps": 60.0, "expected_frames": 180,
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

    def _fake_unified(self, project, plan_, opts, root, ffmpeg,
                      ffprobe, **kw):
        self._write_take(root, "shot-001-capture.mp4", "red")
        normal = {"shot-001": {
            "video": "shot-001-capture.mp4",
            "audio": "shot-001-capture.wav",
            "qa": self._qa("lolnam_cinema")}}
        takes = []
        for index, (key, label, style, color) in enumerate((
                ("top", "俯瞰", "cinema_top", "green"),
                ("third", "三人称", "third", "blue")), 1):
            name = f"shot-001-angle{index}-capture.mp4"
            self._write_take(root, name, color)
            takes.append({"angle_index": index, "key": key,
                          "label": label, "style": style,
                          "params": {}, "video": name,
                          "audio": name.replace(".mp4", ".wav"),
                          "qa": self._qa(style)})
        self._write_take(root, "shot-001-replayonly-capture.mp4",
                         "yellow")
        return {"normal": normal,
                "multiangle": {
                    "takes": {"shot-001": takes}, "failures": [],
                    "shots": {"shot-001": {
                        "normal_style": "lolnam_cinema",
                        "angles": []}}},
                "replayonly": {
                    "takes": {"shot-001": {
                        "video": "shot-001-replayonly-capture.mp4",
                        "audio": "shot-001-replayonly-capture.wav",
                        "qa": self._qa("lolnam_cinema")}},
                    "failures": []}}

    def test_only_two_versions_primary_is_replayonly(self):
        # Own folder: sibling bundles from the music-only test
        # would otherwise (correctly) trigger a remake instead
        # of a fresh production.
        folder = self.root / "two-only"
        folder.mkdir()
        out = folder / "two.mp4"
        logs = []
        with patch.object(production,
                          "capture_shots_with_multiangle",
                          side_effect=self._fake_unified):
            # callout=True must be ignored (abolished), and both
            # version checkboxes off must not stop the two
            # versions in combined filming.
            result = produce(
                dict(self.project, multiangle=False,
                     replayonly=False),
                out, self.ff, self.fp, capture=self.opts,
                preset="clean", callout=True, progress=logs.append)
        self.assertFalse(out.exists())  # no normal mixed MP4
        self.assertFalse((folder / "two.autocine"
                          / "manifest.json").exists())
        self.assertTrue(Path(result["multiangle_output"]).is_file())
        self.assertTrue(Path(result["replayonly_output"]).is_file())
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertEqual(result["manifest"],
                         result["replayonly_manifest"])
        self.assertEqual(result["primary_version"], "replayonly")
        self.assertIsNone(result["normal_output"])
        self.assertEqual(result["versions"]["mode"], "two_versions")
        self.assertFalse(result["versions"]["normal_mixed_produced"])
        self.assertEqual(result["versions"]["produced"],
                         ["multiangle", "replayonly"])
        self.assertTrue(any("通常の混合版は作りません" in m
                            for m in logs))
        self.assertTrue(any("キル表示は廃止" in m for m in logs))
        # D3 phase timers.
        for key in ("prepare_seconds", "capture_seconds",
                    "multiangle_render_seconds",
                    "replayonly_render_seconds", "total_seconds"):
            self.assertIn(key, result["phase_seconds"])
        self.assertTrue(any(m.startswith("所要時間：") for m in logs))
        # B + D5 diagnostics in the primary manifest.
        manifest = _json_read(result["manifest"])
        self.assertEqual(manifest["qa"]["callout"]["status"],
                         "disabled_fix59")
        self.assertEqual(manifest["qa"]["recording_crop_zoom"], 1.0)
        self.assertIn("segment_seconds",
                      manifest["qa"]["phase_seconds"])
        self.assertIn("assemble_qa_seconds",
                      manifest["qa"]["phase_seconds"])
        # Default 3 workers, capped by the 2 shots in this plan.
        self.assertEqual(
            manifest["qa"]["phase_seconds"]["segment_workers"], 2)
        for style in manifest["styles"].values():
            self.assertNotIn("callout", style)
            self.assertNotIn(
                "callout",
                (style.get("presentation") or {}))
        self.assertFalse(
            manifest["direction"]["requested"].get("callout"))
        # fix64: multiangle is recording contrast + 3D climax
        # (recording head/transition, 3D kill), replayonly
        # stays all-3D.
        multi_manifest = _json_read(result["multiangle_manifest"])
        self.assertIn(multi_manifest["qa"]["multiangle_base"],
                      ("recording_contrast_3d_climax",
                       "3d_takes_recording_audio"))
        self.assertEqual(
            multi_manifest["qa"]
            ["multiangle_recording_fallback_shots"], [])
        for row in multi_manifest["segments"]:
            if row["shot_id"] == "shot-001":
                # Filmed shot: contrast structure, kill in 3D.
                self.assertIn(row["multiangle_base"],
                              ("recording_contrast_3d_climax",
                               "3d_takes_recording_audio"))
                self.assertTrue(row["video_from_capture"])
                self.assertIn("source_ranges", row)
            else:
                # Unfilmed shot in this fixture: recording
                # picture at original size fills in.
                self.assertNotIn("multiangle_base", row)
                self.assertFalse(row["video_from_capture"])
        for record in multi_manifest["captures"].values():
            self.assertIn(
                record["qa"]["multiangle"]["base"],
                ("recording_contrast_3d_climax",
                 "3d_takes_recording_audio"))
        # versions.json explains the missing plain MP4.
        diag = _json_read(folder / "two.autocine"
                          / "versions.json")
        self.assertEqual(diag["primary_output"], result["output"])
        self.assertIn("phase_seconds", diag)

    def test_multiangle_failure_still_replayonly_primary(self):
        out = self.root / "replayonly-ok.mp4"

        def unified_no_angles(project, plan_, opts, root, ffmpeg,
                              ffprobe, **kw):
            result = self._fake_unified(project, plan_, opts, root,
                                        ffmpeg, ffprobe, **kw)
            result["multiangle"] = {
                "takes": {}, "shots": {},
                "failures": [{"shot_id": None, "key": None,
                              "label": None, "style": None,
                              "suffix": "",
                              "reason": "synthetic failure"}]}
            return result

        with patch.object(production,
                          "capture_shots_with_multiangle",
                          side_effect=unified_no_angles):
            result = produce(dict(self.project), out, self.ff,
                             self.fp, capture=self.opts,
                             preset="clean")
        self.assertFalse(out.exists())
        self.assertIsNone(result["multiangle_output"])
        self.assertTrue(result["multiangle_error"])
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertEqual(result["primary_version"], "replayonly")

    def test_both_versions_fail_is_production_failure(self):
        out = self.root / "both-fail.mp4"

        def unified_empty(project, plan_, opts, root, ffmpeg,
                          ffprobe, **kw):
            return {"normal": {},
                    "multiangle": {"takes": {}, "shots": {},
                                   "failures": []},
                    "replayonly": {"takes": {}, "failures": []}}

        with patch.object(production,
                          "capture_shots_with_multiangle",
                          side_effect=unified_empty):
            with self.assertRaises(PlanError) as caught:
                produce(dict(self.project), out, self.ff, self.fp,
                        capture=self.opts, preset="clean")
        self.assertIn("通常の混合版は廃止", str(caught.exception))
        self.assertFalse(out.exists())
        self.assertFalse(
            (self.root / "both-fail_multiangle.mp4").exists())
        self.assertFalse(
            (self.root / "both-fail_replayonly.mp4").exists())

    def test_recording_only_single_version_kept(self):
        out = self.root / "single.mp4"
        result = produce(dict(self.project), out, self.ff, self.fp,
                         preset="clean")
        self.assertTrue(Path(result["output"]).is_file())
        self.assertEqual(result["output"], str(out))
        self.assertEqual(result["primary_version"], "normal")
        self.assertEqual(result["normal_output"], str(out))
        self.assertIsNone(result["multiangle_output"])
        self.assertIsNone(result["replayonly_output"])
        self.assertIn("normal_render_seconds",
                      result["phase_seconds"])

    def test_music_only_remake_two_versions_no_filming(self):
        first = self.root / "music-a.mp4"
        with patch.object(production,
                          "capture_shots_with_multiangle",
                          side_effect=self._fake_unified):
            produce(dict(self.project), first, self.ff, self.fp,
                    capture=self.opts, preset="clean")
        second = self.root / "music-b.mp4"
        logs = []
        with patch.object(
                production, "capture_shots_with_multiangle",
                side_effect=AssertionError("must not film")):
            result = produce(
                dict(self.project, music=str(self.music2)),
                second, self.ff, self.fp, capture=self.opts,
                preset="clean", progress=logs.append)
        self.assertTrue(result["music_only_remake"])
        self.assertFalse(second.exists())
        self.assertTrue(Path(result["multiangle_output"]).is_file())
        self.assertTrue(Path(result["replayonly_output"]).is_file())
        self.assertEqual(result["output"],
                         result["replayonly_output"])
        self.assertEqual(result["primary_version"], "replayonly")
        self.assertIsNone(result["normal_output"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
