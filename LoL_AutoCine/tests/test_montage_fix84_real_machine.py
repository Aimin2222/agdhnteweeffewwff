"""fix84: real-machine errors from the 2026-12-15 18:03 Kalista run.

1. Beat pulse: FFmpeg max() takes exactly two arguments; the
   16-strong-beat expression failed to parse and both versions
   died.  Nested max(max(a,b),c) keeps the same envelope.
2. shot-004 hard camera QA truncated it AND the finale
   (16.2s vs a 27.9s music section).  With recording footage
   available the failed shot is filled with the recording
   picture (no black placeholder), duration is kept, and the
   remaining shots are still filmed.
3. The log had no AI line at all when no model was selected;
   every path now logs whether local AI judgment ran.
"""
import pathlib
import re
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio import media, production
from montage_studio.live_capture import capture_shots
from montage_studio.production_render import _beat_pulse_parts
import importlib
_truncate = importlib.import_module("test_montage_truncate_export")
OPTS = _truncate.OPTS
hand_plan = _truncate.hand_plan


class BeatPulseNestedMaxTest(unittest.TestCase):
    def test_sixteen_strong_beats_nested_max(self):
        # The real run had 16 strong beats in 16.2s.
        frames = [19 + 53 * i for i in range(16)]
        plan = {"duration_frames": 1800,
                "strong_beat_frames": frames}
        parts, label = _beat_pulse_parts("v", plan)
        self.assertEqual(label, "vpulse")
        expr = parts[0]
        self.assertEqual(expr.count("cos("), 16)
        # Every max( must have exactly two arguments: the
        # nested form starts max(max(max(... and never has a
        # top-level comma list inside one max call.
        self.assertIn("max(max(max(", expr)
        # Balanced parentheses overall.
        self.assertEqual(expr.count("("), expr.count(")"))

    def test_expression_parses_in_real_ffmpeg(self):
        ffmpeg, _ = media.tools()
        frames = [19 + 53 * i for i in range(16)]
        plan = {"duration_frames": 1800,
                "strong_beat_frames": frames}
        parts, _ = _beat_pulse_parts("0:v", plan)
        # [0:v]eq=...[vpulse] -> plain -vf chain.
        vf = parts[0].split("]", 1)[1].rsplit("[", 1)[0]
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=size=320x180:rate=60:duration=2",
             "-vf", vf, "-frames:v", "30", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])


class CaptureRecordingFallbackTest(unittest.TestCase):
    def test_failed_shot_filled_by_recording_not_truncated(self):
        helper = _truncate.CaptureTruncationTests()
        _truncate.CaptureTruncationTests.setUpClass()
        calls = []

        def record(*args):
            calls.append(args[7].name)
            take = helper._record_ok(*args)
            if len(calls) == 2:
                take.duration = 0.2  # clip ran out, as in fix49
            return take

        p = hand_plan()
        original_duration = p["duration_frames"]
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            project = helper._project(root)
            recording = root / "recording.mp4"
            recording.write_bytes(b"synthetic")
            project["recording"] = str(recording)
            # Conventional backend fixture: game-side
            # recording off for this synthetic capture.
            with mock.patch.dict(
                    os.environ, {"MONTAGE_GAME_RECORDING": "0"}):
                results = capture_shots(
                    project, p, OPTS, root, helper.ff, helper.fp,
                    backend=helper._backend(record),
                    progress=log.append)
        # shot-002 unfilmed (render fills it with recording),
        # but the plan keeps both shots and its full duration.
        self.assertEqual(sorted(results), ["shot-001"])
        self.assertEqual([s["shot_id"] for s in p["shots"]],
                         ["shot-001", "shot-002"])
        self.assertEqual(p["duration_frames"], original_duration)
        self.assertNotIn("truncation", p)
        fallback = p.get("capture_recording_fallback") or []
        self.assertEqual([r["shot_id"] for r in fallback],
                         ["shot-002"])
        self.assertTrue(any("録画映像で補い" in m for m in log))
        self.assertFalse(any("切り捨てました" in m for m in log))


class AiLogExplicitTest(unittest.TestCase):
    def test_every_ai_path_logs(self):
        src = pathlib.Path(production.__file__).read_text(
            encoding="utf-8")
        for token in ("を使用しました",
                      "を使えなかったためルール判断で",
                      "モデル未選択のため",
                      "ではないため使わず、ルール判断で制作します"):
            self.assertIn(token, src)
        # No black-placeholder filler anywhere in production.
        self.assertNotIn("color=c=black", src)


if __name__ == "__main__":
    unittest.main()
