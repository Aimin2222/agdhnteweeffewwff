"""fix36-A NVENC probe ladder expansion tests.

Synthetic/mocked only: no real GPU exists on this VM, so the
ladder is driven by a mocked subprocess.run (encoder list with
banner, then one result per probe/confirmation encode; a
successful .mp4 probe writes a dummy file, as real FFmpeg
would).  Real NVENC acceptance on the GTX 1070 Ti is a PC
batch-test item.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import media

FF = "ffmpeg"
VERSION_LINE = ("ffmpeg version 7.1 Copyright (c) 2000-2024 "
                "the FFmpeg developers")
DRIVER_STDERR = (
    b"[h264_nvenc @ 0x1234] Driver does not support the required "
    b"nvenc API version. Required: 12.0 Found: 11.1\n"
    b"[h264_nvenc @ 0x1234] The minimum required Nvidia driver "
    b"for nvenc is 522.00 or newer\n"
    b"Error initializing output stream\n"
    b"Invalid argument\n")


class _Result:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _ladder_run(outcomes, calls, stderr=DRIVER_STDERR,
                encoders=b" V....D h264_nvenc NVENC H.264\n"):
    """subprocess.run fake: encoder list (with version banner on
    stderr, as real FFmpeg without -hide_banner), then one result
    per encode in `outcomes` (True = succeeds; "empty" = exit 0
    but writes no mp4 packets)."""
    queue = list(outcomes)

    def fake(args, **kwargs):
        args = [str(a) for a in args]
        calls.append(args)
        if "-encoders" in args:
            return _Result(0, encoders,
                           (VERSION_LINE + "\n").encode())
        outcome = queue.pop(0)
        if outcome is True:
            if args[-1].endswith(".mp4"):
                Path(args[-1]).write_bytes(b"x" * 256)
            return _Result(0)
        if outcome == "empty":
            return _Result(0)
        return _Result(1, b"", stderr)
    return fake


def _candidate_index(name):
    return [c[0] for c in media.NVENC_PROBE_CANDIDATES].index(name)


class LadderDefinitionTests(unittest.TestCase):
    def test_first_five_are_the_fix35_ladder_unchanged(self):
        for candidate, (name, head) in zip(
                media.NVENC_PROBE_CANDIDATES, media.NVENC_PROFILES):
            self.assertEqual(
                candidate,
                (name, head, media._NVENC_VIDEO_TAIL,
                 "testsrc2=size=1920x1080:rate=60:duration=0.5",
                 (), "null", False))

    def test_ladder_is_wide_and_names_unique(self):
        names = [c[0] for c in media.NVENC_PROBE_CANDIDATES]
        self.assertGreaterEqual(len(names), 20)
        self.assertEqual(len(names), len(set(names)))
        joined = " ".join(
            " ".join([c[0], *c[1], *c[2], c[3], *c[4], c[5]])
            for c in media.NVENC_PROBE_CANDIDATES)
        for token in ("nv12", "-gpu", "constqp", "cbr", "vbr",
                      "medium", "fast", "slow", "high", "4.2",
                      "format=nv12", "color=s=1920x1080",
                      "1280x720", "mp4", "-bf"):
            self.assertIn(token, joined)
        # A minimal no-tail candidate exists (no GOP/timescale).
        self.assertTrue(any("-g" not in c[2]
                            and "-video_track_timescale" not in c[2]
                            for c in media.NVENC_PROBE_CANDIDATES))

    def test_production_args_never_carry_probe_only_options(self):
        for name, head, tail, _src, _extra, _out, _confirm in \
                media.NVENC_PROBE_CANDIDATES:
            args = media._nvenc_args_for((name, head, tail))
            self.assertEqual(args[:2], ["-c:v", "h264_nvenc"])
            self.assertNotIn("-vf", args)
            self.assertNotIn("-frames:v", args)
            self.assertIn("-pix_fmt", args)

    def test_diagnostic_candidates_require_confirmation(self):
        for candidate in media.NVENC_PROBE_CANDIDATES:
            name, _head, _tail, src, extra, _out, confirm = candidate
            diagnostic = ("-vf" in extra or "-frames:v" in extra
                          or "1920x1080" not in src)
            if diagnostic:
                self.assertTrue(confirm, name)


class LadderProbeTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()

    def test_mp4_nv12_candidate_adopted_with_its_production_args(self):
        # fix35 five fail (the PC shape), the nv12/mp4 variant of
        # the same p5 head passes and is adopted as-is.
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False] * 5 + [True], calls)):
            ok, reason = media.probe_nvenc(FF)
            self.assertTrue(ok)
            self.assertEqual(reason, "")
            self.assertEqual(media.nvenc_profile_name(FF),
                             "p5_hq_vbr_cq21_nv12_mp4")
            args = media.nvenc_encode_args(FF)
        self.assertEqual(len(calls), 1 + 6)
        probe_call = calls[-1]
        self.assertTrue(probe_call[-1].endswith(".mp4"))
        # Temp probe file is cleaned up with its directory.
        self.assertFalse(Path(probe_call[-1]).exists())
        self.assertEqual(args[args.index("-pix_fmt") + 1], "nv12")
        self.assertNotIn("yuv420p", args)
        self.assertIn("p5", args)

    def test_empty_mp4_result_is_not_adopted(self):
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False] * 5 + ["empty", True], calls)):
            ok, _reason = media.probe_nvenc(FF)
            self.assertTrue(ok)
            self.assertEqual(
                media.nvenc_profile_name(FF),
                "medium_vbr_hq_cq22_nv12_gpu0_mp4")

    def test_diagnostic_pass_needs_production_confirmation(self):
        # Trial-style color/1-frame passes, then the confirmation
        # encode (exact production args, 1080p60, real mp4) must
        # also pass before adoption.
        index = _candidate_index("trial_color_p5_1frame")
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False] * index + [True, True],
                               calls)):
            ok, _reason = media.probe_nvenc(FF)
            self.assertTrue(ok)
            self.assertEqual(media.nvenc_profile_name(FF),
                             "trial_color_p5_1frame")
            args = media.nvenc_encode_args(FF)
        diagnostic, confirmation = calls[-2], calls[-1]
        self.assertIn("color=s=1920x1080:r=60:d=0.1", diagnostic)
        self.assertIn("-frames:v", diagnostic)
        self.assertIn("color=s=1920x1080:r=60:d=0.5", confirmation)
        self.assertNotIn("-frames:v", confirmation)
        self.assertNotIn("-vf", confirmation)
        self.assertTrue(confirmation[-1].endswith(".mp4"))
        # Confirmation encodes exactly the adopted production args.
        at = confirmation.index("-c:v")
        self.assertEqual(confirmation[at:-1], args)

    def test_diagnostic_pass_with_failed_confirmation_not_adopted(self):
        # -vf format=nv12 passes but its production equivalent
        # (-pix_fmt nv12, no -vf) fails confirmation: not adopted.
        # The 720p color diagnostic shares those exact production
        # args, so its confirmation is the already-failed argv and
        # is not re-run; the ladder continues to the next distinct
        # candidate, whose confirmation passes.
        index = _candidate_index("vf_nv12_medium_constqp_qp21_gpu0")
        calls = []
        outcomes = [False] * index + [True, False, True, True, True]
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run(outcomes, calls)):
            ok, _reason = media.probe_nvenc(FF)
            self.assertTrue(ok)
            self.assertEqual(
                media.nvenc_profile_name(FF),
                "testsrc720p30_minimal_b12m_nv12_gpu0")
            args = media.nvenc_encode_args(FF)
        self.assertNotIn("-vf", args)
        self.assertEqual(args[args.index("-pix_fmt") + 1], "nv12")
        self.assertIn("-gpu", args)

    def test_all_candidates_fail_reason_is_actionable(self):
        calls = []
        total = len(media.NVENC_PROBE_CANDIDATES)
        # Every candidate fails; diagnostic ones never reach
        # confirmation, so exactly one encode per candidate.
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False] * total, calls)):
            ok, reason = media.probe_nvenc(FF)
            self.assertIsNone(media.nvenc_encode_args(FF))
            self.assertIsNone(media.nvenc_profile_name(FF))
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1 + total)
        self.assertIn(f"試した候補{total}件", reason)
        # Cause lines from the middle of stderr, not just the tail.
        self.assertIn("nvenc API version", reason)
        self.assertIn("minimum required Nvidia driver", reason)
        self.assertIn("Error initializing output stream", reason)
        # ffmpeg version line + driver/build guidance in Japanese.
        self.assertIn(VERSION_LINE, reason)
        self.assertIn("NVIDIAドライバ", reason)
        self.assertIn("ffmpegビルド", reason)

    def test_no_nvenc_in_list_reason_has_version_and_guidance(self):
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([], calls,
                               encoders=b" V....D libx264 x\n")):
            ok, reason = media.probe_nvenc(FF)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)  # no candidate encodes
        self.assertIn("一覧", reason)
        self.assertIn("試した候補0件", reason)
        self.assertIn(VERSION_LINE, reason)
        self.assertIn("ドライバ", reason)


class ErrorSummaryTests(unittest.TestCase):
    def test_picks_cause_lines_not_just_the_tail(self):
        summary = media._nvenc_error_summary(DRIVER_STDERR, 1)
        self.assertIn("API version", summary)
        self.assertIn("minimum required", summary)
        self.assertIn("Invalid argument", summary)
        self.assertNotIn("@ 0x", summary)

    def test_cuda_load_failure_is_kept(self):
        summary = media._nvenc_error_summary(
            b"[h264_nvenc @ 0x1] Cannot load libcuda.so.1\n"
            b"Nothing was written into output file, because at "
            b"least one of its streams received no packets.\n", 255)
        self.assertIn("Cannot load libcuda.so.1", summary)

    def test_empty_stderr_falls_back_to_exit_code(self):
        self.assertIn("終了コード 1",
                      media._nvenc_error_summary(b"", 1))

    def test_fix35_seeded_profile_shape_still_works(self):
        media._NVENC_PROBE_CACHE[FF] = {
            "ok": True, "reason": "",
            "profile": media.NVENC_PROFILES[2], "tried": 3}
        try:
            args = media.nvenc_encode_args(FF)
        finally:
            media._NVENC_PROBE_CACHE.clear()
        self.assertIn("vbr_hq", args)
        self.assertEqual(args[args.index("-pix_fmt") + 1], "yuv420p")


if __name__ == "__main__":
    unittest.main()
