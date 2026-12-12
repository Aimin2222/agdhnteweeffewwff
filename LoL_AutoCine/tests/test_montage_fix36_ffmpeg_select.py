"""fix36-D FFmpeg candidate selection tests.

Mocked only: no real GPU / NVENC / nvidia-smi on this VM.
Candidate pairs are fake files; NVENC probing is either a fake
probe_nvenc seeding the probe cache, or the real ladder driven
by a mocked subprocess.run.  Covers:

* GPU cache (BtbN 8.1.4) is the first candidate, PATH second,
  C:\\ffmpeg\\bin third; the first pair that NVENC-encodes wins
  and later candidates are not probed.
* All candidates failing returns the first pair (libx264
  fallback upstream), never raises, and folds the other
  candidates' generation mismatch into the chosen reason (QA).
* Same binary via PATH and C:\\ffmpeg\\bin is probed once.
* Single candidate / prefer_nvenc=False (CPU policy) does not
  probe in tools(); explicit args are respected unprobed.
* Probe failure retains the FULL stderr, detects the
  required-API / minimum-driver generation mismatch, gives
  Japanese Pascal guidance, and records the nvidia-smi driver
  version when available (ignored when not).
* Probe results are cached: repeat tools() re-probes nothing.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import media
from montage_studio.media import MediaError

MSG = "既存のFFmpegとffprobeをPATHに用意してください（自動DLなし）"
VERSION_LINE = ("ffmpeg version 9.1 Copyright (c) 2000-2026 "
                "the FFmpeg developers")
MISMATCH_STDERR = (
    b"Input #0, lavfi, from 'testsrc2':\n"
    b"UNIQUE_FULL_LINE_ONLY_IN_RETAINED_STDERR\n"
    b"[h264_nvenc @ 0x1234] Driver does not support the required "
    b"nvenc API version. Required: 13.1 Found: 13.0\n"
    b"[h264_nvenc @ 0x1234] The minimum required Nvidia driver "
    b"for nvenc is 610.00 or newer\n"
    b"Error initializing output stream\n"
    b"Invalid argument\n")


def _fake_bin(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ" + b"\x00" * 64)
    return str(path.resolve())


class _Result:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class SelectionTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.gpu = (_fake_bin(root / "gpu" / "ffmpeg.exe"),
                    _fake_bin(root / "gpu" / "ffprobe.exe"))
        self.path = (_fake_bin(root / "path" / "ffmpeg"),
                     _fake_bin(root / "path" / "ffprobe"))
        self.cbin = (_fake_bin(root / "cbin" / "ffmpeg.exe"),
                     _fake_bin(root / "cbin" / "ffprobe.exe"))
        media._NVENC_PROBE_CACHE.clear()
        media._LAST_TOOL_SELECTION.clear()
        media._DRIVER_VERSION_CACHE.update(known=False, value=None)
        self.addCleanup(media._NVENC_PROBE_CACHE.clear)
        self.addCleanup(media._LAST_TOOL_SELECTION.clear)
        self.addCleanup(media._DRIVER_VERSION_CACHE.update,
                        known=False, value=None)

    def _which(self, path_pair=True, nvidia_smi=None):
        def which(name):
            if name == "nvidia-smi":
                return nvidia_smi
            if not path_pair:
                return None
            return {"ffmpeg": self.path[0],
                    "ffprobe": self.path[1]}.get(name)
        return which

    def _candidates(self, gpu=True, path_pair=True, cbin=True,
                    nvidia_smi=None):
        return (patch.object(media, "_gpu_cache_tools",
                             return_value=self.gpu if gpu else None),
                patch.object(media, "_c_ffmpeg_tools",
                             return_value=self.cbin if cbin else None),
                patch.object(shutil, "which",
                             side_effect=self._which(path_pair,
                                                     nvidia_smi)))

    def _fake_probe(self, outcomes, calls, mismatch_ffmpeg=None):
        def probe(ffmpeg):
            calls.append(ffmpeg)
            ok = outcomes[ffmpeg]
            media._NVENC_PROBE_CACHE[ffmpeg] = {
                "ok": ok, "reason": "" if ok else "テスト失敗理由",
                "profile": media.NVENC_PROFILES[0] if ok else None,
                "tried": 1, "errors": [],
                "ffmpeg_version": VERSION_LINE,
                "driver_version": "582.78",
                "generation_mismatch": (
                    {"required_api": "13.1", "found_api": "13.0",
                     "minimum_driver": "610"}
                    if ffmpeg == mismatch_ffmpeg else None)}
            return ok, "" if ok else "テスト失敗理由"
        return probe


class CandidateSelectionTests(SelectionTestBase):
    def test_gpu_cache_first_and_stops_at_first_success(self):
        calls = []
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=self._fake_probe(
                    {self.gpu[0]: True}, calls)):
            got = media.tools()
        self.assertEqual(got, self.gpu)
        self.assertEqual(calls, [self.gpu[0]])  # PATH/C not probed
        detail = media.tool_selection_detail()
        self.assertEqual(detail["chosen_source"],
                         "GPUキャッシュ（BtbN 8.1.4）")
        self.assertEqual([c["source"] for c in detail["candidates"]],
                         ["GPUキャッシュ（BtbN 8.1.4）", "PATH",
                          r"C:\ffmpeg\bin"])
        self.assertEqual([c["probed"] for c in detail["candidates"]],
                         [True, False, False])

    def test_path_wins_when_gpu_cache_fails(self):
        calls = []
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=self._fake_probe(
                    {self.gpu[0]: False, self.path[0]: True}, calls)):
            got = media.tools()
        self.assertEqual(got, self.path)
        self.assertEqual(calls, [self.gpu[0], self.path[0]])

    def test_c_bin_wins_when_gpu_and_path_fail(self):
        calls = []
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=self._fake_probe(
                    {self.gpu[0]: False, self.path[0]: False,
                     self.cbin[0]: True}, calls)):
            got = media.tools()
        self.assertEqual(got, self.cbin)
        self.assertEqual(calls,
                         [self.gpu[0], self.path[0], self.cbin[0]])

    def test_all_fail_returns_first_pair_with_combined_reason(self):
        # CPU fallback must not break: tools() returns the GPU
        # pair instead of raising, and the PATH build's 610
        # generation mismatch is folded into the chosen reason
        # that QA records.
        calls = []
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=self._fake_probe(
                    {self.gpu[0]: False, self.path[0]: False,
                     self.cbin[0]: False}, calls,
                    mismatch_ffmpeg=self.path[0])):
            got = media.tools()
        self.assertEqual(got, self.gpu)
        ok, reason = media.probe_nvenc(self.gpu[0])  # cached
        self.assertFalse(ok)
        self.assertIn("他のFFmpeg候補もNVENC不可", reason)
        self.assertIn("PATHのffmpeg", reason)
        self.assertIn("世代不一致", reason)
        self.assertIn("ドライバ610以上", reason)
        self.assertIn("BtbN 8.1.4", reason)
        self.assertIn("570以上", reason)
        self.assertIn("Pascalは580系が上限", reason)
        detail = media.tool_selection_detail()
        self.assertTrue(all(c["probed"] and c["ok"] is False
                            for c in detail["candidates"]))
        # Repeating tools() does not duplicate the note.
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=self._fake_probe(
                    {self.gpu[0]: False, self.path[0]: False,
                     self.cbin[0]: False}, calls,
                    mismatch_ffmpeg=self.path[0])):
            media.tools()
        _ok, reason2 = media.probe_nvenc(self.gpu[0])
        self.assertEqual(reason2.count("他のFFmpeg候補もNVENC不可"), 1)

    def test_same_binary_via_path_and_c_bin_probed_once(self):
        calls = []
        gpu_p, _c_p, which_p = self._candidates()
        with gpu_p, which_p, patch.object(
                media, "_c_ffmpeg_tools", return_value=self.path), \
                patch.object(media, "probe_nvenc",
                             side_effect=self._fake_probe(
                                 {self.gpu[0]: False,
                                  self.path[0]: True}, calls)):
            got = media.tools()
        self.assertEqual(got, self.path)
        self.assertEqual(calls, [self.gpu[0], self.path[0]])
        self.assertEqual(len(media.tool_selection_detail()
                             ["candidates"]), 2)

    def test_single_candidate_does_not_probe(self):
        gpu_p, c_p, which_p = self._candidates(gpu=False, cbin=False)
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=AssertionError("must not probe")):
            got = media.tools()
        self.assertEqual(got, self.path)
        self.assertIn("候補が1件", media.tool_selection_detail()["note"])

    def test_prefer_nvenc_false_does_not_probe(self):
        # CPU policy / preview / ffprobe-only callers.
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=AssertionError("must not probe")):
            got = media.tools(prefer_nvenc=False)
        self.assertEqual(got, self.gpu)  # GPU cache still first

    def test_no_candidates_raises_historical_message(self):
        gpu_p, c_p, which_p = self._candidates(
            gpu=False, path_pair=False, cbin=False)
        with gpu_p, c_p, which_p:
            with self.assertRaises(MediaError) as cm:
                media.tools()
        self.assertEqual(str(cm.exception), MSG)

    def test_half_path_pair_is_not_a_candidate(self):
        # PATH ffmpeg without ffprobe: complete GPU pair wins,
        # halves are never mixed across builds.
        def which(name):
            return self.path[0] if name == "ffmpeg" else None
        with patch.object(media, "_gpu_cache_tools",
                          return_value=self.gpu), \
                patch.object(media, "_c_ffmpeg_tools",
                             return_value=None), \
                patch.object(shutil, "which", side_effect=which), \
                patch.object(media, "probe_nvenc",
                             side_effect=AssertionError("one candidate")):
            got = media.tools()
        self.assertEqual(got, self.gpu)


class ExplicitArgsTests(SelectionTestBase):
    def test_both_explicit_respected_without_probing(self):
        with patch.object(media, "_gpu_cache_tools",
                          side_effect=AssertionError("no lookup")), \
                patch.object(media, "probe_nvenc",
                             side_effect=AssertionError("no probe")):
            got = media.tools(ffmpeg=self.path[0],
                              ffprobe=self.path[1])
        self.assertEqual(got, self.path)
        self.assertEqual(media.tool_selection_detail()
                         ["chosen_source"], "明示指定")

    def test_explicit_ffmpeg_kept_sibling_ffprobe_filled(self):
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=AssertionError("explicit ffmpeg")):
            got = media.tools(ffmpeg=self.cbin[0])
        self.assertEqual(got, self.cbin)

    def test_explicit_ffprobe_kept_ffmpeg_nvenc_selected(self):
        calls = []
        gpu_p, c_p, which_p = self._candidates()
        with gpu_p, c_p, which_p, patch.object(
                media, "probe_nvenc",
                side_effect=self._fake_probe(
                    {self.gpu[0]: False, self.path[0]: True}, calls)):
            got = media.tools(ffprobe=self.cbin[1])
        self.assertEqual(got, (self.path[0], self.cbin[1]))
        self.assertEqual(calls, [self.gpu[0], self.path[0]])


class ProbeCacheIntegrationTests(SelectionTestBase):
    def test_repeat_tools_reprobes_nothing(self):
        # Real ladder, mocked subprocess: GPU build fails every
        # candidate, PATH build passes the first.  Two tools()
        # calls probe each binary's encoder list exactly once.
        encoders_calls = []

        def fake_run(args, **kwargs):
            args = [str(a) for a in args]
            if "-encoders" in args:
                encoders_calls.append(args[0])
                return _Result(0, b" V....D h264_nvenc NVENC\n",
                               (VERSION_LINE + "\n").encode())
            if args[0] == self.path[0]:
                return _Result(0)
            return _Result(1, b"", MISMATCH_STDERR)

        gpu_p, c_p, which_p = self._candidates(cbin=False)
        with gpu_p, c_p, which_p, patch.object(
                media.subprocess, "run", side_effect=fake_run):
            first = media.tools()
            second = media.tools()
        self.assertEqual(first, self.path)
        self.assertEqual(second, self.path)
        self.assertEqual(encoders_calls, [self.gpu[0], self.path[0]])


class GenerationMismatchTests(SelectionTestBase):
    def test_parse_required_api_and_minimum_driver(self):
        mismatch = media._nvenc_generation_mismatch(MISMATCH_STDERR)
        self.assertEqual(mismatch, {"required_api": "13.1",
                                    "found_api": "13.0",
                                    "minimum_driver": "610"})

    def test_parse_minimum_driver_only(self):
        mismatch = media._nvenc_generation_mismatch(
            "The minimum required driver 570 or newer")
        self.assertEqual(mismatch["minimum_driver"], "570")
        self.assertIsNone(mismatch["required_api"])

    def test_generic_failure_is_not_a_mismatch(self):
        self.assertIsNone(media._nvenc_generation_mismatch(
            b"Cannot load libcuda.so.1\nInvalid argument\n"))
        self.assertIsNone(media._nvenc_generation_mismatch(""))

    def _all_fail_run(self, stderr, nvidia_smi=None):
        calls = []

        def fake_run(args, **kwargs):
            args = [str(a) for a in args]
            calls.append(args)
            if nvidia_smi and args[0] == nvidia_smi:
                return _Result(0, b"582.78\n")
            if "-encoders" in args:
                return _Result(0, b" V....D h264_nvenc NVENC\n",
                               (VERSION_LINE + "\n").encode())
            return _Result(1, b"", stderr)
        return fake_run, calls

    def test_all_fail_retains_full_stderr_and_guides(self):
        fake_run, calls = self._all_fail_run(
            MISMATCH_STDERR, nvidia_smi="/fake/nvidia-smi")
        with patch.object(shutil, "which",
                          side_effect=self._which(
                              nvidia_smi="/fake/nvidia-smi")), \
                patch.object(media.subprocess, "run",
                             side_effect=fake_run):
            ok, reason = media.probe_nvenc(self.path[0])
        self.assertFalse(ok)
        # Japanese generation-mismatch guidance for QA.
        for text in ("世代不一致", "NVENC API 13.1", "13.0",
                     "ドライバ610以上", "Pascalは580系が上限",
                     "BtbN 8.1.4", "570以上",
                     "ドライバ更新だけではNVENCは使えません",
                     "NVIDIAドライバ版: 582.78", VERSION_LINE):
            self.assertIn(text, reason)
        detail = media.nvenc_probe_detail(self.path[0])
        self.assertEqual(detail["driver_version"], "582.78")
        self.assertEqual(detail["generation_mismatch"]
                         ["minimum_driver"], "610")
        self.assertEqual(detail["ffmpeg_version"], VERSION_LINE)
        # Full stderr retained per candidate, including lines the
        # summary drops.
        self.assertEqual(len(detail["errors"]),
                         len(media.NVENC_PROBE_CANDIDATES))
        self.assertIn("UNIQUE_FULL_LINE_ONLY_IN_RETAINED_STDERR",
                      detail["errors"][0]["stderr"])
        self.assertIn("required nvenc API version",
                      detail["errors"][0]["stderr"])
        self.assertEqual(detail["errors"][0]["returncode"], 1)
        # nvidia-smi queried exactly once.
        self.assertEqual(
            [c for c in calls if c[0] == "/fake/nvidia-smi"],
            [["/fake/nvidia-smi", "--query-gpu=driver_version",
              "--format=csv,noheader"]])

    def test_driver_unavailable_is_ignored(self):
        fake_run, calls = self._all_fail_run(MISMATCH_STDERR)
        with patch.object(shutil, "which",
                          side_effect=self._which(nvidia_smi=None)), \
                patch.object(media.subprocess, "run",
                             side_effect=fake_run):
            ok, reason = media.probe_nvenc(self.path[0])
        self.assertFalse(ok)
        self.assertNotIn("NVIDIAドライバ版:", reason)
        self.assertIn("世代不一致", reason)
        self.assertIsNone(media.nvenc_probe_detail(self.path[0])
                          ["driver_version"])
        self.assertTrue(all("nvidia-smi" not in c[0] for c in calls))

    def test_reachable_minimum_driver_says_update_may_work(self):
        stderr = (b"[h264_nvenc @ 0x1] The minimum required Nvidia "
                  b"driver for nvenc is 570.00 or newer\n"
                  b"Invalid argument\n")
        fake_run, _calls = self._all_fail_run(stderr)
        with patch.object(shutil, "which",
                          side_effect=self._which(nvidia_smi=None)), \
                patch.object(media.subprocess, "run",
                             side_effect=fake_run):
            ok, reason = media.probe_nvenc(self.path[0])
        self.assertFalse(ok)
        self.assertIn("ドライバ570以上", reason)
        self.assertIn("ドライバ更新でも届く可能性", reason)
        self.assertNotIn("更新だけでは", reason)

    def test_detail_of_unprobed_ffmpeg_is_none_without_probing(self):
        with patch.object(media.subprocess, "run",
                          side_effect=AssertionError("no probe")):
            self.assertIsNone(media.nvenc_probe_detail(self.path[0]))


if __name__ == "__main__":
    unittest.main()
