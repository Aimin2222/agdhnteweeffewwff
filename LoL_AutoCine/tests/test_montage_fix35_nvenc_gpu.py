"""fix35-A NVENC profile ladder + GPU decode tests.

Synthetic/mocked only: no real GPU exists on this VM, so the
ladder is driven by a mocked subprocess.run (encoder list +
per-candidate test encodes) and the render paths by a mocked
media.call that records argv and writes a dummy candidate.
Real NVENC acceptance on the GTX 1070 Ti is a PC batch-test item.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import media, production_render
from montage_studio.production_render import (
    _assemble_concat, _assemble_xfade, _gpu_decode_args,
    _stabilized_capture, _strip_gpu_decode, render_checked,
    render_segment)

FF = "ffmpeg"
SHOT = {"source_start": 0, "source_end": 60, "output_start": 0,
        "output_end": 60, "anchor_output": 30, "events": []}
STYLE = {"style": "clean", "grade": 0.0, "accent": 0.0}


class _Result:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _ladder_run(outcomes, calls):
    """subprocess.run fake: encoder list, then one result per
    ladder candidate in `outcomes` (True = encode succeeds)."""
    queue = list(outcomes)

    def fake(args, **kwargs):
        args = [str(a) for a in args]
        calls.append(args)
        if "-encoders" in args:
            return _Result(0, b" V....D h264_nvenc NVENC H.264\n")
        ok = queue.pop(0)
        if ok:
            return _Result(0)
        return _Result(1, b"", b"Invalid argument\n"
                               b"Error initializing output stream\n")
    return fake


def _seed_profile(index):
    media._NVENC_PROBE_CACHE[FF] = {
        "ok": True, "reason": "",
        "profile": media.NVENC_PROFILES[index], "tried": index + 1}


class LadderDefinitionTests(unittest.TestCase):
    def test_ladder_order_and_heads(self):
        self.assertEqual(
            [name for name, _ in media.NVENC_PROFILES],
            ["p5_hq_vbr_cq18", "p4_vbr_cq19_bf0",
             "medium_vbr_hq_cq19", "medium_constqp_qp18",
             "minimal_b35m"])
        heads = [list(head) for _, head in media.NVENC_PROFILES]
        self.assertEqual(heads[0], ["-preset", "p5", "-tune", "hq",
                                    "-rc", "vbr", "-cq", "18",
                                    "-b:v", "0", "-maxrate", "50M",
                                    "-bufsize", "100M"])
        self.assertEqual(heads[1], ["-preset", "p4", "-rc", "vbr",
                                    "-cq", "19", "-b:v", "0",
                                    "-maxrate", "50M", "-bufsize",
                                    "100M", "-bf", "0"])
        self.assertEqual(heads[2], ["-preset", "medium", "-rc",
                                    "vbr_hq", "-cq", "19", "-b:v", "0",
                                    "-maxrate", "50M", "-bufsize",
                                    "100M"])
        self.assertEqual(heads[3], ["-preset", "medium", "-rc",
                                    "constqp", "-qp", "18"])
        self.assertEqual(heads[4], ["-b:v", "35M"])


class LadderProbeTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()

    def test_adopts_first_profile_that_encodes_at_1080p60(self):
        # Pascal shape: p5/-tune and p4 rejected, the old
        # medium/vbr_hq form accepted.
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False, False, True], calls)):
            ok, reason = media.probe_nvenc(FF)
            self.assertTrue(ok)
            self.assertEqual(reason, "")
            self.assertEqual(media.nvenc_profile_name(FF),
                             "medium_vbr_hq_cq19")
            args = media.nvenc_encode_args(FF)
        # Encoder list + exactly 3 candidate encodes, in order,
        # each at the production size/rate (not 1280x720).
        self.assertEqual(len(calls), 4)
        for call, (_name, head) in zip(calls[1:], media.NVENC_PROFILES):
            self.assertIn("testsrc2=size=1920x1080:rate=60:duration=0.5",
                          call)
            self.assertNotIn("1280x720", " ".join(call))
            at = call.index("h264_nvenc")
            self.assertEqual(call[at + 1:at + 1 + len(head)], list(head))
        self.assertEqual(args[:2], ["-c:v", "h264_nvenc"])
        self.assertIn("vbr_hq", args)
        self.assertNotIn("p5", args)

    def test_result_is_cached(self):
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([True], calls)):
            first = media.probe_nvenc(FF)
            second = media.probe_nvenc(FF)
            media.nvenc_encode_args(FF)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 2)  # list + one candidate only
        self.assertEqual(len(media._NVENC_PROBE_CACHE), 1)

    def test_all_candidates_fail_reason_has_count_and_last_error(self):
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False] * 23, calls)), \
                patch.object(media, "_nvidia_driver_version",
                             return_value=None):
            ok, reason = media.probe_nvenc(FF)
            self.assertIsNone(media.nvenc_encode_args(FF))
            self.assertIsNone(media.nvenc_profile_name(FF))
        self.assertFalse(ok)
        self.assertEqual(len(calls), 24)  # list + all 23 candidates
        self.assertIn("試した候補23件", reason)
        self.assertIn("Error initializing output stream", reason)

    def test_no_nvenc_in_list_tries_no_candidate(self):
        calls = []

        def fake(args, **kwargs):
            calls.append([str(a) for a in args])
            return _Result(0, b" V....D libx264 libx264 H.264\n")

        with patch("montage_studio.media.subprocess.run", fake):
            ok, reason = media.probe_nvenc(FF)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)
        self.assertIn("一覧", reason)
        self.assertIn("試した候補0件", reason)

    def test_encode_args_probes_when_not_probed_yet(self):
        calls = []
        with patch("montage_studio.media.subprocess.run",
                   _ladder_run([False, True], calls)):
            args = media.nvenc_encode_args(FF)
        self.assertIn("p4", args)
        self.assertEqual(media.cached_nvenc_profile_name(FF),
                         "p4_vbr_cq19_bf0")
        # Returned list is a copy: mutating it must not poison
        # the next caller.
        args.append("bogus")
        self.assertNotIn("bogus", media.nvenc_encode_args(FF))

    def test_cached_profile_name_never_probes(self):
        with patch("montage_studio.media.subprocess.run",
                   side_effect=AssertionError("must not probe")):
            self.assertIsNone(media.cached_nvenc_profile_name(FF))


class GpuDecodeArgTests(unittest.TestCase):
    def test_gpu_decode_args_only_for_nvenc_non_draft(self):
        self.assertEqual(_gpu_decode_args("h264_nvenc"),
                         ["-hwaccel", "cuda"])
        self.assertEqual(_gpu_decode_args("h264_nvenc", draft=True), [])
        self.assertEqual(_gpu_decode_args("libx264"), [])

    def test_strip_gpu_decode(self):
        args = ["ffmpeg", "-ss", "0", "-hwaccel", "cuda", "-i", "a.mp4",
                "-hwaccel", "cuda", "-i", "b.mp4", "-c:v", "h264_nvenc"]
        self.assertEqual(_strip_gpu_decode(args),
                         ["ffmpeg", "-ss", "0", "-i", "a.mp4",
                          "-i", "b.mp4", "-c:v", "h264_nvenc"])


class _CaptureCall:
    """media.call fake: records argv, writes a dummy output file
    (last argv), optionally failing the first N calls."""

    def __init__(self, fail_first=0):
        self.calls = []
        self.fail_first = fail_first

    def __call__(self, args, **kwargs):
        args = [str(a) for a in args]
        self.calls.append(args)
        if len(self.calls) <= self.fail_first:
            raise media.MediaError("CUDA device creation failed")
        Path(args[-1]).write_bytes(b"x" * 128)
        return subprocess.CompletedProcess(args, 0, b"", b"")


class SegmentGpuTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory(prefix="ac fix35 ")
        self.root = Path(self.tmp.name)
        self.source = self.root / "recording.mp4"
        self.source.write_bytes(b"dummy")

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()
        self.tmp.cleanup()

    def _render(self, capture, **kw):
        report = {}
        with patch.object(media, "call", capture):
            used = render_segment(self.source, SHOT,
                                  self.root / "seg.mov", FF, STYLE,
                                  decode_report=report, **kw)
        return used, report

    def test_nvenc_segment_uses_adopted_profile_and_gpu_decode(self):
        _seed_profile(2)  # medium_vbr_hq_cq19 (Pascal form)
        capture = _CaptureCall()
        used, report = self._render(capture, encoder="h264_nvenc")
        self.assertEqual(used, "h264_nvenc")
        (args,) = capture.calls
        # -hwaccel cuda sits before the video input.
        self.assertLess(args.index("-hwaccel"), args.index("-i"))
        self.assertEqual(args[args.index("-hwaccel") + 1], "cuda")
        # Adopted profile head, not the fixed p5 head.
        self.assertIn("vbr_hq", args)
        self.assertNotIn("p5", args)
        self.assertEqual(report, {"encoder": "h264_nvenc",
                                  "encoder_profile": "medium_vbr_hq_cq19",
                                  "gpu_decode": True})

    def test_gpu_decode_failure_retries_cpu_decode_same_encoder(self):
        _seed_profile(3)  # medium_constqp_qp18
        capture = _CaptureCall(fail_first=1)
        used, report = self._render(capture, encoder="h264_nvenc")
        self.assertEqual(used, "h264_nvenc")
        self.assertEqual(len(capture.calls), 2)
        self.assertIn("-hwaccel", capture.calls[0])
        retry = capture.calls[1]
        self.assertNotIn("-hwaccel", retry)
        self.assertIn("h264_nvenc", retry)
        self.assertIn("constqp", retry)
        self.assertFalse(report["gpu_decode"])
        self.assertEqual(report["encoder_profile"],
                         "medium_constqp_qp18")

    def test_libx264_segment_has_no_gpu_decode(self):
        capture = _CaptureCall()
        used, report = self._render(capture, encoder="libx264")
        self.assertEqual(used, "libx264")
        self.assertNotIn("-hwaccel", capture.calls[0])
        self.assertEqual(report["encoder_profile"], None)
        self.assertFalse(report["gpu_decode"])

    def test_draft_stays_libx264_without_probe_or_gpu(self):
        capture = _CaptureCall()
        with patch.object(media, "probe_nvenc",
                          side_effect=AssertionError("draft probes")):
            used, report = self._render(capture, encoder="h264_nvenc",
                                        draft=True)
        self.assertEqual(used, "libx264")
        args = capture.calls[0]
        self.assertNotIn("-hwaccel", args)
        self.assertNotIn("h264_nvenc", args)
        self.assertIn("ultrafast", args)
        self.assertFalse(report["gpu_decode"])

    def test_stabilize_intermediate_uses_nvenc_and_gpu_decode(self):
        _seed_profile(3)
        capture_file = self.root / "take.mp4"
        capture_file.write_bytes(b"dummy")
        capture = _CaptureCall(fail_first=1)  # GPU decode fails once
        report = {}
        with patch.dict(os.environ, {"MONTAGE_STABILIZE": "1"}), \
                patch.object(production_render, "_ffmpeg_has_filter",
                          lambda ff, name: name == "deshake"), \
                patch.object(media, "call", capture):
            out, method = _stabilized_capture(
                capture_file, FF, self.root / "seg.mov",
                encoder="h264_nvenc", report=report)
        self.assertEqual(method, "deshake")
        self.assertIsNotNone(out)
        self.assertEqual(len(capture.calls), 2)
        self.assertIn("-hwaccel", capture.calls[0])
        retry = capture.calls[1]
        self.assertNotIn("-hwaccel", retry)
        self.assertIn("h264_nvenc", retry)
        self.assertIn("constqp", retry)
        self.assertEqual(report["encoder"], "h264_nvenc")
        self.assertEqual(report["encoder_profile"],
                         "medium_constqp_qp18")
        self.assertFalse(report["gpu_decode"])


class AssembleGpuTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory(prefix="ac fix35 asm ")
        self.root = Path(self.tmp.name)
        self.music = self.root / "music.wav"
        self.music.write_bytes(b"dummy")
        for i in range(2):
            (self.root / f"segment-{i:04d}.mov").write_bytes(b"dummy")

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()
        self.tmp.cleanup()

    def test_xfade_uses_adopted_nvenc_and_gpu_decode(self):
        _seed_profile(4)  # minimal_b35m
        capture = _CaptureCall()
        plan = {"duration_frames": 120,
                "shots": [{"output_start": 0, "output_end": 60},
                          {"output_start": 60, "output_end": 120}]}
        with patch.object(media, "call", capture), \
                patch.object(media, "verify_candidate",
                             return_value=128), \
                patch.object(media, "verify_output", return_value={}):
            _candidate, qa = _assemble_xfade(
                self.root, ["segment-0000.mov", "segment-0001.mov"],
                self.music, plan, 0.0, FF, "ffprobe", lambda m: None,
                [("fade", 0.2)])
        (args,) = capture.calls
        # GPU decode on both segment inputs, not on the music.
        self.assertEqual(args.count("-hwaccel"), 2)
        self.assertIn("h264_nvenc", args)
        self.assertIn("35M", args)
        self.assertEqual(qa["assemble_encoder"], "h264_nvenc")
        self.assertEqual(qa["assemble_encoder_profile"], "minimal_b35m")
        self.assertTrue(qa["assemble_gpu_decode"])
        self.assertEqual(qa["video_encoder"], "h264_nvenc")

    def test_xfade_without_adoption_stays_libx264(self):
        # Nothing probed/adopted upstream (e.g. cpu policy):
        # assemble must not probe on its own.
        capture = _CaptureCall()
        plan = {"duration_frames": 120,
                "shots": [{"output_start": 0, "output_end": 60},
                          {"output_start": 60, "output_end": 120}]}
        with patch.object(media, "call", capture), \
                patch.object(media, "verify_candidate",
                             return_value=128), \
                patch.object(media, "verify_output", return_value={}), \
                patch("montage_studio.media.subprocess.run",
                      side_effect=AssertionError("assemble probes")):
            _candidate, qa = _assemble_xfade(
                self.root, ["segment-0000.mov", "segment-0001.mov"],
                self.music, plan, 0.0, FF, "ffprobe", lambda m: None,
                [("fade", 0.2)])
        self.assertNotIn("-hwaccel", capture.calls[0])
        self.assertIn("libx264", capture.calls[0])
        self.assertEqual(qa["assemble_encoder"], "libx264")
        self.assertIsNone(qa["assemble_encoder_profile"])
        self.assertFalse(qa["assemble_gpu_decode"])

    def test_concat_copies_video_and_records_it(self):
        _seed_profile(0)
        capture = _CaptureCall()
        plan = {"duration_frames": 60,
                "shots": [{"output_start": 0, "output_end": 60}]}
        with patch.object(media, "call", capture), \
                patch.object(media, "verify_candidate",
                             return_value=128), \
                patch.object(media, "verify_output", return_value={}):
            _candidate, qa = _assemble_concat(
                self.root, ["segment-0000.mov"], self.music, plan,
                0.0, FF, "ffprobe", lambda m: None)
        args = capture.calls[0]
        self.assertEqual(args[args.index("-c:v") + 1], "copy")
        self.assertNotIn("-hwaccel", args)
        self.assertEqual(qa["assemble_encoder"], "copy")
        self.assertIsNone(qa["assemble_encoder_profile"])
        self.assertFalse(qa["assemble_gpu_decode"])


class RenderCheckedRecordTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory(prefix="ac fix35 row ")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()
        self.tmp.cleanup()

    def test_row_records_profile_and_gpu_decode(self):
        def fake_segment(source, shot, candidate, ffmpeg, style, **kw):
            Path(candidate).write_bytes(b"x" * 128)
            kw["decode_report"].update(
                {"encoder": "h264_nvenc",
                 "encoder_profile": "medium_vbr_hq_cq19",
                 "gpu_decode": True})
            return "h264_nvenc"

        with patch.object(media, "probe_nvenc", return_value=(True, "")), \
                patch.object(production_render, "render_segment",
                             fake_segment), \
                patch.object(production_render, "verify_segment",
                             return_value={}), \
                patch.object(media, "verify_candidate",
                             return_value=128):
            row = render_checked("recording.mp4", SHOT, self.root,
                                 "seg.mov", FF, "ffprobe", STYLE,
                                 encoder_policy="auto")
        self.assertEqual(row["encoder"], "h264_nvenc")
        self.assertFalse(row["encoder_fallback"])
        self.assertEqual(row["encoder_profile"], "medium_vbr_hq_cq19")
        self.assertTrue(row["gpu_decode"])


if __name__ == "__main__":
    unittest.main()
