# -*- coding: utf-8 -*-
"""Assemble join: own concat demuxer, no burned-in text.

Aimin 2026-12-14: top-left scene label and bottom-right credit
text are unwanted; the join must not burn any text in.
"""
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from roast_app import material as rm


def _segments(n=2):
    scenes = [{"time": 100 + i * 60, "kind": "kill",
               "opponent_champion": "アニー"} for i in range(n)]
    return [{"index": i, "start": i * 2, "end": i * 2 + 2,
             "duration": 2.0, "video_start": i * 2.0,
             "scenes": [scenes[i]]} for i in range(n)]


class AssembleArgvTest(unittest.TestCase):
    def _clips(self, root, n=2):
        clips = []
        for i in range(n):
            clip = root / f"scene-{i:03d}.mp4"
            clip.write_bytes(b"x" * 2048)
            clips.append(clip)
        return clips

    def test_concat_demuxer_no_burned_text(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seen = []

            def runner(argv):
                seen.append(argv)
                Path(argv[-1]).write_bytes(b"y" * 4096)

            out = rm.assemble(self._clips(root), _segments(),
                              root / "out.mp4", "ffmpeg", root,
                              runner=runner)
            self.assertTrue(out.is_file())
            argv = seen[0]
            self.assertEqual(argv.count("-i"), 2)  # concat + silence
            self.assertIn("concat", argv)
            graph = argv[argv.index("-filter_complex") + 1]
            self.assertNotIn("subtitles=", graph)
            self.assertNotIn("drawtext=", graph)
            self.assertNotIn("ass=", graph)
            lst = (root / "roast_segments.ffconcat").read_text()
            self.assertIn("file 'scene-000.mp4'", lst)

    def test_failure_falls_back_and_logs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = []

            def runner(argv):
                calls.append(argv)
                if len(calls) == 1:
                    raise RuntimeError("boom-stderr")
                Path(argv[-1]).write_bytes(b"y" * 4096)

            with mock.patch.object(
                    rm, "detect_encoder",
                    return_value="h264_nvenc"), mock.patch.object(
                    rm, "detect_encoder_report",
                    return_value=("h264_nvenc", "test", None)):
                out = rm.assemble(self._clips(root), _segments(),
                                  root / "out.mp4", "ffmpeg", root,
                                  runner=runner)
            self.assertTrue(out.is_file())
            self.assertGreaterEqual(len(calls), 2)  # GPU -> CPU
            log = (root / "ffmpeg_assemble.log").read_text()
            self.assertIn("boom-stderr", log)

    def test_all_attempts_fail_raises_with_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def runner(argv):
                raise RuntimeError("always-broken")

            with self.assertRaises(rm.RoastMaterialError) as ctx:
                rm.assemble(self._clips(root), _segments(),
                            root / "out.mp4", "ffmpeg", root,
                            runner=runner)
            self.assertIn("always-broken", str(ctx.exception))
            self.assertIn("撮影済みクリップは残っています",
                          str(ctx.exception))


class RetryFolderTest(unittest.TestCase):
    def test_find_retry_folder(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            done = base / "20261214-1000_X_roast"
            (done / ".autocine" / "roast").mkdir(parents=True)
            (done / ".autocine" / "roast" / "scene-000.mp4").write_bytes(b"x")
            (done / "20261214-1000_X_roast_material.mp4").write_bytes(b"x")
            pending = base / "20261214-1318_Aphelios_roast"
            (pending / ".autocine" / "roast").mkdir(parents=True)
            (pending / ".autocine" / "roast" / "scene-000.mp4").write_bytes(b"x")
            self.assertEqual(rm.find_retry_folder(base), pending)

    def test_find_retry_folder_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(rm.find_retry_folder(td))


if __name__ == "__main__":
    unittest.main()
