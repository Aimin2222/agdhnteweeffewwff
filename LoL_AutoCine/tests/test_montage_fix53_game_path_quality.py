"""fix53: game-recording path bug + 1080p quality + neutral colour.

Real-machine log 2026-12-13 21:13: every take fell back with
"録画先パスが不正です: WindowsPath('E:/lol/montage/...webm')"
because build_recording_request required str while live_capture
passes a Path.  Duplicate frames were 35-88% (effective
10-39fps) on the conventional capture fallback.
"""
import tempfile
import unittest
from pathlib import Path, PureWindowsPath

from montage_studio import game_recording, media, presentation
from montage_studio import production_render


class PathTests(unittest.TestCase):
    def test_windows_path_object_accepted(self):
        req = game_recording.build_recording_request(
            PureWindowsPath(
                "E:/lol/montage/20261213-2113_Kalista_montage"
                ".autocine/shot-001-capture-game.webm"),
            161.8, 167.6)
        self.assertIsInstance(req["path"], str)
        self.assertTrue(req["path"].startswith("E:\\lol\\montage\\"))
        self.assertTrue(req["path"].endswith(
            "shot-001-capture-game.webm"))
        self.assertEqual((req["width"], req["height"]), (1920, 1080))
        self.assertTrue(req["enforceFrameRate"])
        self.assertTrue(req["lossless"])

    def test_posix_path_and_drive_slashes(self):
        self.assertEqual(
            game_recording.normalize_recording_path(
                Path("/tmp/a/b.webm")), "/tmp/a/b.webm")
        self.assertEqual(
            game_recording.normalize_recording_path("E:/a/b.webm"),
            "E:\\a\\b.webm")

    def test_bad_paths_rejected(self):
        for bad in (None, b"x.webm", "", "  ", 123):
            with self.assertRaises(ValueError):
                game_recording.normalize_recording_path(bad)

    def test_record_game_take_creates_parent_and_sends_str(self):
        posts = []

        class Api:
            def get(self, path):
                return {"recording": False}

            def post(self, path, body):
                posts.append(dict(body))
                # simulate client finishing immediately
                Path(body["path"]).parent.mkdir(
                    parents=True, exist_ok=True)
                Path(body["path"]).write_bytes(b"x" * 64)
                return {}

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "new.autocine" / "shot-001-game.webm"
            diag = game_recording.record_game_take(
                Api(), out, 10.0, 12.0)
            self.assertTrue(out.is_file())
            self.assertEqual(diag["output"], str(out))
        sent = [p for p in posts if p.get("recording")]
        self.assertEqual(len(sent), 1)
        self.assertIsInstance(sent[0]["path"], str)


class QualityTests(unittest.TestCase):
    def test_convert_near_lossless(self):
        args = game_recording.convert_args("ffmpeg", "a.webm", "b.mp4")
        self.assertEqual(args[args.index("-crf") + 1], "12")

    def test_nvenc_quality_first(self):
        name, head = media.NVENC_PROFILES[0]
        self.assertEqual(name, "p5_hq_vbr_cq18")
        self.assertEqual(head[head.index("-cq") + 1], "18")
        self.assertEqual(head[head.index("-maxrate") + 1], "50M")
        self.assertIn("-cq", production_render.ENCODE_NVENC)
        enc = production_render.ENCODE_NVENC
        self.assertEqual(enc[enc.index("-cq") + 1], "18")
        self.assertEqual(
            production_render.ENCODE[
                production_render.ENCODE.index("-crf") + 1], "16")


class ColourTests(unittest.TestCase):
    def test_grade_neutral_leaning(self):
        # fix56: re-warmed after 0153 blue-grey measurement.
        grade = presentation.UNIFIED_GRADE
        self.assertEqual(grade["balance"], (0.10, -0.015, -0.12))
        self.assertEqual(grade["saturation"], 0.84)
        self.assertEqual(grade["contrast"], 1.06)

    def test_render_chain_mirrors_grade(self):
        shot = {"output_start": 0, "output_end": 60,
                "anchor_output": 30, "events": []}
        style = {"style": "clean", "grade": 0.0, "accent": 0.0}
        vf = production_render.effect_filter(style, shot)
        self.assertIn("saturation=0.84", vf)
        self.assertIn("rm=0.10", vf)
        self.assertIn("bm=-0.12", vf)


if __name__ == "__main__":
    unittest.main()
