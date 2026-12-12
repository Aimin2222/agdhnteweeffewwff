"""FFmpeg/ffprobe discovery tests: PATH, GPU cache, C:\\ffmpeg\\bin, and setup.

New test file for the ffmpeg-fix task. Existing tests/test_montage_*.py
files are NOT edited (test-file policy, 2026-12-09).

Covers:
* media.tools() PATH hit (existing behavior unchanged)
* media.tools() PATH miss + GPU cache hit returns both binaries
* media.tools() GPU cache with ffmpeg but no ffprobe falls through
  (does not return a half pair), including a ffprobe whose SHA does
  not match installed.json and a cache without a recorded ffprobe SHA
* media.tools() with neither PATH nor cache raises the same MediaError
* media.tools() explicit args override PATH and the GPU cache
* tools/setup_gpu_ffmpeg.py install_archive() extracts BOTH ffmpeg.exe
  and ffprobe.exe and records both SHAs in installed.json
* install_archive() rejects an archive whose SHA does not match, and
  an archive without ffprobe.exe
* the GPU build URL / SHA point at the live BtbN 8.1.4 build (the old
  autobuild-2026-10-08-13-05 URL is dead / 404)
* setup() installs the pinned GPU build even when system FFmpeg
  is on PATH (fix36-E), falling back to it if the download fails
* START_MONTAGE_STUDIO.bat prepares FFmpeg before starting the GUI

Run from this directory (the ffmpeg-fix-step1 staging root):
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from montage_studio import media
from montage_studio.media import MediaError
from core import gpu_binary
import setup_gpu_ffmpeg

NEW_URL = ("https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/"
           "autobuild-2026-12-09-12-43/ffmpeg-n8.1.4-6-gb017be31ff-win64-gpl-8.1.zip")
NEW_SHA = "2ae8b48ef406864f9863d2a5b3037550afd9c4fd8cfff3ce730c198582f0a576"
OLD_SHA = "6e63b4f8aae35949f4a5b471784f97a51b29b2466038769e3f8ecf513316ec6c"
OLD_URL_PART = "autobuild-2026-10-08-13-05"
MSG = "既存のFFmpegとffprobeをPATHに用意してください（自動DLなし）"


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _fake_bin(path, marker=b"MZ"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(marker + b"\x00" * 64)
    return path


class ToolsPathTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _bin(self, name):
        return _fake_bin(self.root / name)

    def test_path_hit_unchanged(self):
        ff = self._bin("ffmpeg")
        fp = self._bin("ffprobe")

        def which(name):
            return str(ff) if name == "ffmpeg" else str(fp) if name == "ffprobe" else None

        with patch.object(shutil, "which", side_effect=which):
            got = media.tools()
        self.assertEqual(got, (str(ff.resolve()), str(fp.resolve())))

    def test_explicit_args_override_everything(self):
        ff = self._bin("ffmpeg")
        fp = self._bin("ffprobe")
        other_ff = self._bin("other_ffmpeg")
        other_fp = self._bin("other_ffprobe")

        def which(name):
            return str(other_ff) if name == "ffmpeg" else str(other_fp)

        with patch.object(shutil, "which", side_effect=which), \
                patch.object(gpu_binary, "verified_gpu_binary",
                             return_value=str(other_ff)):
            got = media.tools(ffmpeg=str(ff), ffprobe=str(fp))
        self.assertEqual(got, (str(ff.resolve()), str(fp.resolve())))

    def _gpu_cache(self, with_ffprobe=True, ffprobe_sha=True):
        """Build a fake GPU cache dir; return (ffmpeg path, cache dir)."""
        cache = self.root / "gpu_cache"
        sha = "a" * 64
        bindir = cache / sha
        ff = _fake_bin(bindir / "ffmpeg.exe")
        if with_ffprobe:
            fp = _fake_bin(bindir / "ffprobe.exe")
            probe_sha = _sha256_file(fp) if ffprobe_sha else "0" * 64
        else:
            probe_sha = "0" * 64
        info = {"archive_sha256": sha, "exe_sha256": _sha256_file(ff),
                "source": NEW_URL}
        if ffprobe_sha:
            info["ffprobe_sha256"] = probe_sha
        (cache / "installed.json").write_text(json.dumps(info), encoding="utf-8")
        return str(ff), cache

    def test_path_miss_gpu_cache_hit_returns_both(self):
        ff, _cache = self._gpu_cache(with_ffprobe=True)
        fp = str(Path(ff).with_name("ffprobe.exe"))
        with patch.object(shutil, "which", return_value=None), \
                patch.object(gpu_binary, "verified_gpu_binary", return_value=ff):
            got = media.tools()
        self.assertEqual(got, (str(Path(ff).resolve()), str(Path(fp).resolve())))

    def test_gpu_cache_without_ffprobe_falls_through(self):
        ff, _cache = self._gpu_cache(with_ffprobe=False)
        with patch.object(shutil, "which", return_value=None), \
                patch.object(gpu_binary, "verified_gpu_binary", return_value=ff):
            with self.assertRaises(MediaError) as cm:
                media.tools()
        self.assertEqual(str(cm.exception), MSG)

    def test_gpu_cache_ffprobe_sha_mismatch_falls_through(self):
        ff, _cache = self._gpu_cache(with_ffprobe=True, ffprobe_sha=False)
        with patch.object(shutil, "which", return_value=None), \
                patch.object(gpu_binary, "verified_gpu_binary", return_value=ff):
            with self.assertRaises(MediaError) as cm:
                media.tools()
        self.assertEqual(str(cm.exception), MSG)

    def test_gpu_cache_without_ffprobe_sha_record_falls_through(self):
        # Legacy cache: ffprobe.exe exists but installed.json has no
        # ffprobe_sha256 key, so the pair is not trusted.
        cache = self.root / "gpu_cache2"
        sha = "b" * 64
        bindir = cache / sha
        ff = _fake_bin(bindir / "ffmpeg.exe")
        _fake_bin(bindir / "ffprobe.exe")
        info = {"archive_sha256": sha, "exe_sha256": _sha256_file(ff),
                "source": NEW_URL}
        (cache / "installed.json").write_text(json.dumps(info), encoding="utf-8")
        with patch.object(shutil, "which", return_value=None), \
                patch.object(gpu_binary, "verified_gpu_binary", return_value=str(ff)):
            with self.assertRaises(MediaError) as cm:
                media.tools()
        self.assertEqual(str(cm.exception), MSG)

    def test_neither_path_nor_cache_raises_same_message(self):
        with patch.object(shutil, "which", return_value=None), \
                patch.object(gpu_binary, "verified_gpu_binary", return_value=None):
            with self.assertRaises(MediaError) as cm:
                media.tools()
        self.assertEqual(str(cm.exception), MSG)


class SetupGpuFfmpegTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _make_zip(self, with_ffprobe=True):
        zpath = self.root / "ffmpeg.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            z.writestr("ffmpeg-n8.1.4-6-gb017be31ff-win64-gpl-8.1/bin/ffmpeg.exe",
                       b"MZ" + b"\x00" * 100)
            if with_ffprobe:
                z.writestr("ffmpeg-n8.1.4-6-gb017be31ff-win64-gpl-8.1/bin/ffprobe.exe",
                           b"MZ" + b"\x00" * 80)
            z.writestr("ffmpeg-n8.1.4-6-gb017be31ff-win64-gpl-8.1/LICENSE.txt", b"lic")
        return zpath

    @staticmethod
    def _fake_run(cmd, **kwargs):
        if "-filters" in cmd:
            return subprocess.CompletedProcess(cmd, 0,
                                               stdout="program_opencl\n avgblur_opencl\n",
                                               stderr="")
        if "-encoders" in cmd:
            return subprocess.CompletedProcess(cmd, 0,
                                               stdout="h264_nvenc\n libx264\n",
                                               stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def test_install_archive_extracts_both_and_records_shas(self):
        zpath = self._make_zip(with_ffprobe=True)
        zsha = _sha256_file(zpath)
        cache = self.root / "cache"
        with patch.object(setup_gpu_ffmpeg, "GPU_ARCHIVE_SHA256", zsha), \
                patch.object(setup_gpu_ffmpeg.subprocess, "run",
                             side_effect=self._fake_run):
            out = setup_gpu_ffmpeg.install_archive(zpath, cache=cache)
        target = cache / zsha
        self.assertEqual(Path(out), target / "ffmpeg.exe")
        self.assertTrue((target / "ffmpeg.exe").is_file())
        self.assertTrue((target / "ffprobe.exe").is_file())
        info = json.loads((cache / "installed.json").read_text(encoding="utf-8"))
        self.assertEqual(info["archive_sha256"], zsha)
        self.assertEqual(info["exe_sha256"], _sha256_file(target / "ffmpeg.exe"))
        self.assertEqual(info["ffprobe_sha256"], _sha256_file(target / "ffprobe.exe"))
        self.assertEqual(info["source"], setup_gpu_ffmpeg.GPU_BUILD_URL)

    def test_install_archive_rejects_bad_archive_sha(self):
        zpath = self._make_zip(with_ffprobe=True)
        cache = self.root / "cache"
        with patch.object(setup_gpu_ffmpeg, "GPU_ARCHIVE_SHA256", "0" * 64):
            with self.assertRaises(RuntimeError):
                setup_gpu_ffmpeg.install_archive(zpath, cache=cache)

    def test_install_archive_requires_ffprobe(self):
        zpath = self._make_zip(with_ffprobe=False)
        zsha = _sha256_file(zpath)
        cache = self.root / "cache"
        with patch.object(setup_gpu_ffmpeg, "GPU_ARCHIVE_SHA256", zsha), \
                patch.object(setup_gpu_ffmpeg.subprocess, "run",
                             side_effect=self._fake_run):
            with self.assertRaises(RuntimeError):
                setup_gpu_ffmpeg.install_archive(zpath, cache=cache)

    def test_gpu_build_url_and_sha_are_live_btbn(self):
        self.assertEqual(gpu_binary.GPU_BUILD_URL, NEW_URL)
        self.assertEqual(gpu_binary.GPU_ARCHIVE_SHA256, NEW_SHA)
        self.assertNotEqual(gpu_binary.GPU_ARCHIVE_SHA256, OLD_SHA)
        self.assertNotIn(OLD_URL_PART, gpu_binary.GPU_BUILD_URL)
        self.assertEqual(len(gpu_binary.GPU_ARCHIVE_SHA256), 64)
        int(gpu_binary.GPU_ARCHIVE_SHA256, 16)

    def test_system_ffmpeg_ready_via_path(self):
        with patch.object(shutil, "which", return_value="/usr/bin/ffmpeg"):
            self.assertTrue(setup_gpu_ffmpeg._system_ffmpeg_ready())
        with patch.object(shutil, "which", return_value=None):
            self.assertFalse(setup_gpu_ffmpeg._system_ffmpeg_ready())

    def test_setup_installs_gpu_build_even_when_system_ffmpeg_ready(self):
        # fix36-E: PATH FFmpeg no longer skips the install (a new
        # PATH build can demand a driver Pascal GPUs cannot
        # install).  With the GPU cache missing, setup() must
        # attempt the download; if it fails, it falls back to the
        # system FFmpeg and returns instead of stopping the app.
        with patch.object(setup_gpu_ffmpeg.sys, "platform", "win32"), \
                patch.object(setup_gpu_ffmpeg, "_system_ffmpeg_ready",
                             return_value=True), \
                patch.object(setup_gpu_ffmpeg, "verified_gpu_binary",
                             return_value=None), \
                patch.object(setup_gpu_ffmpeg.urllib.request, "urlopen",
                             side_effect=OSError("no network")) as dl:
            self.assertIsNone(setup_gpu_ffmpeg.setup())
            dl.assert_called_once()

    def test_start_bat_prepares_ffmpeg_before_gui(self):
        bat = (ROOT / "START_MONTAGE_STUDIO.bat").read_text(encoding="utf-8")
        setup_idx = bat.lower().find("setup_gpu_ffmpeg.py")
        gui_idx = bat.lower().find("python -m montage_studio --gui")
        self.assertGreaterEqual(setup_idx, 0, "BAT must run setup_gpu_ffmpeg.py")
        self.assertGreaterEqual(gui_idx, 0, "BAT must start the GUI")
        self.assertLess(setup_idx, gui_idx, "setup must run before the GUI")


if __name__ == "__main__":
    unittest.main()
