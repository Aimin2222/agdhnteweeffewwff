"""NVENC ffmpeg selection: prefer a build whose trial encode passes."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from roast_app import material as rm


class NvencPickTest(unittest.TestCase):
    def setUp(self):
        rm._ENCODER_CACHE.clear()
        self.addCleanup(rm._ENCODER_CACHE.clear)

    def _make_tools(self, root, name):
        folder = Path(root) / name
        folder.mkdir()
        for exe in ("ffmpeg", "ffprobe"):
            (folder / exe).write_bytes(b"x")
        return str(folder / "ffmpeg")

    def test_prefers_nvenc_passing_ffmpeg(self):
        with tempfile.TemporaryDirectory() as td:
            cpu_only = self._make_tools(td, "cpu")
            gpu = self._make_tools(td, "gpu")
            dirs = [str(Path(cpu_only).parent),
                    str(Path(gpu).parent)]

            def fake_report(path):
                if str(path) == gpu:
                    return ("h264_nvenc", "ok", ["-c:v", "h264_nvenc"])
                return ("libx264", "no nvenc", None)

            with mock.patch.object(rm, "_ffmpeg_candidate_dirs",
                                   return_value=dirs), \
                    mock.patch.object(rm, "detect_encoder_report",
                                      side_effect=fake_report):
                ffmpeg, ffprobe = rm.find_ffmpeg_tools()
            self.assertEqual(ffmpeg, gpu)
            self.assertTrue(ffprobe.endswith("ffprobe"))

    def test_falls_back_to_first_when_none_pass(self):
        with tempfile.TemporaryDirectory() as td:
            first = self._make_tools(td, "a")
            second = self._make_tools(td, "b")
            dirs = [str(Path(first).parent),
                    str(Path(second).parent)]
            with mock.patch.object(rm, "_ffmpeg_candidate_dirs",
                                   return_value=dirs), \
                    mock.patch.object(
                        rm, "detect_encoder_report",
                        return_value=("libx264", "no", None)):
                ffmpeg, _probe = rm.find_ffmpeg_tools()
            self.assertEqual(ffmpeg, first)

    def test_old_preset_variant_present(self):
        variants = rm._nvenc_arg_variants()
        self.assertTrue(any("fast" in v for v in variants))
        self.assertTrue(any("-b:v" in v and "8M" in v
                            for v in variants))


if __name__ == "__main__":
    unittest.main()
