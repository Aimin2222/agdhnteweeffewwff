"""fix59 Part D speed: NVENC conversion/composite + 3 angles.

Synthetic data only.  The VM has no NVENC GPU, so NVENC
availability is mocked at media.probe_nvenc (the probe ladder
itself is covered by fix35/fix36 tests) and the libx264
fallback is exercised both with fake runners and with real
FFmpeg.  Covers:

- media.nvenc_cq_encode_args: cq rewrite on the adopted
  profile, bitrate cap dropped, constqp/minimal rungs,
  unavailable -> None;
- convert_args default argv unchanged (libx264 CRF12),
  NVENC argv carries cq16 + -hwaccel cuda before -i;
- convert_game_recording attempt chain NVENC+GPU-decode ->
  NVENC+CPU-decode -> libx264, unavailable -> libx264 only,
  encoder="cpu" never probes, all-fail diagnostics,
  pre-existing dst never deleted, timing/encoder record;
- composite_take NVENC cq18, failure -> libx264 CRF14,
  unavailable -> libx264, result timing/encoder record,
  real-FFmpeg fallback composite;
- MAX_EXTRA_ANGLES 5 -> 3 (priority order kept, finale
  spiral first) and slice_windows still tiling [0, duration]
  exactly with 1+3 angles (no coverage gap, kill protected).

Run from this directory:
    python3 tests/test_montage_fix59_speed.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio import game_recording, media
from montage_studio.multiangle import (
    COMPOSITE_NVENC_CQ, MAX_EXTRA_ANGLES, composite_take,
    extra_angles, slice_windows)
from montage_studio.planner import PlanError

FAKE_FFMPEG = "ffmpeg-fix59-fake"


def _nvenc_available(test, profile=None):
    """Mock a GPU: probe succeeds; adopted profile is the
    ladder head (or ``profile``) via the probe cache."""
    media._NVENC_PROBE_CACHE.pop(FAKE_FFMPEG, None)
    if profile is not None:
        media._NVENC_PROBE_CACHE[FAKE_FFMPEG] = {
            "ok": True, "profile": profile}
        test.addCleanup(
            media._NVENC_PROBE_CACHE.pop, FAKE_FFMPEG, None)
    patcher = mock.patch.object(
        media, "probe_nvenc", return_value=(True, ""))
    patcher.start()
    test.addCleanup(patcher.stop)


def _nvenc_unavailable(test, reason="no gpu (mock)"):
    media._NVENC_PROBE_CACHE.pop(FAKE_FFMPEG, None)
    patcher = mock.patch.object(
        media, "probe_nvenc", return_value=(False, reason))
    patcher.start()
    test.addCleanup(patcher.stop)
    return patcher


class NvencCqArgsTests(unittest.TestCase):
    def test_cq_rewrite_and_cap_dropped(self):
        _nvenc_available(self)
        got = media.nvenc_cq_encode_args(FAKE_FFMPEG, 16)
        args = got["args"]
        self.assertEqual(args[args.index("-c:v") + 1], "h264_nvenc")
        self.assertEqual(args[args.index("-cq") + 1], "16")
        self.assertNotIn("-maxrate", args)
        self.assertNotIn("-bufsize", args)
        self.assertEqual(got["profile_name"], "p5_hq_vbr_cq18")
        self.assertEqual(got["cq"], 16)
        self.assertTrue(got["cq_applied"])
        # Adopted preset/tail survive untouched.
        self.assertEqual(args[args.index("-preset") + 1], "p5")
        self.assertIn("-pix_fmt", args)

    def test_cq18_for_composite(self):
        _nvenc_available(self)
        got = media.nvenc_cq_encode_args(
            FAKE_FFMPEG, COMPOSITE_NVENC_CQ)
        self.assertEqual(
            got["args"][got["args"].index("-cq") + 1], "18")

    def test_unavailable_returns_none(self):
        _nvenc_unavailable(self)
        self.assertIsNone(
            media.nvenc_cq_encode_args(FAKE_FFMPEG, 16))

    def test_constqp_rung_rewrites_qp(self):
        profile = ("medium_constqp_qp18",
                   ("-preset", "medium", "-rc", "constqp",
                    "-qp", "18"),
                   ("-pix_fmt", "nv12", "-bf", "0"))
        _nvenc_available(self, profile)
        got = media.nvenc_cq_encode_args(FAKE_FFMPEG, 16)
        args = got["args"]
        self.assertEqual(args[args.index("-qp") + 1], "16")
        self.assertNotIn("-cq", args)
        self.assertTrue(got["cq_applied"])
        self.assertEqual(args[args.index("-pix_fmt") + 1], "nv12")

    def test_minimal_rung_unchanged_no_cq(self):
        profile = ("minimal_b35m", ("-b:v", "35M"),
                   ("-pix_fmt", "nv12", "-bf", "0"))
        _nvenc_available(self, profile)
        got = media.nvenc_cq_encode_args(FAKE_FFMPEG, 16)
        self.assertIn("h264_nvenc", got["args"])
        self.assertEqual(
            got["args"][got["args"].index("-b:v") + 1], "35M")
        self.assertFalse(got["cq_applied"])
        self.assertIsNone(got["cq"])

    def test_invalid_cq_rejected(self):
        for bad in (-1, 52, "16", True, None):
            with self.subTest(cq=bad), \
                    self.assertRaises(ValueError):
                media.nvenc_cq_encode_args(FAKE_FFMPEG, bad)


class ConvertArgsTests(unittest.TestCase):
    def test_default_argv_is_old_cpu_conversion(self):
        args = game_recording.convert_args(
            "ffmpeg", "a.webm", "b.mp4")
        self.assertIn("libx264", args)
        self.assertEqual(args[args.index("-crf") + 1], "12")
        self.assertNotIn("-hwaccel", args)
        self.assertNotIn("h264_nvenc", args)

    def test_nvenc_argv_gpu_decode_before_input(self):
        _nvenc_available(self)
        nvenc = media.nvenc_cq_encode_args(FAKE_FFMPEG, 16)
        args = game_recording.convert_args(
            FAKE_FFMPEG, "a.webm", "b.mp4",
            encode_args=nvenc["args"], gpu_decode=True)
        self.assertLess(args.index("-hwaccel"), args.index("-i"))
        self.assertEqual(args[args.index("-hwaccel") + 1], "cuda")
        self.assertIn("h264_nvenc", args)
        self.assertEqual(args[args.index("-cq") + 1], "16")
        self.assertNotIn("-crf", args)
        # Exactly one -pix_fmt: the adopted tail's.
        self.assertEqual(args.count("-pix_fmt"), 1)
        self.assertEqual(args[-1], "b.mp4")

    def test_retime_filter_kept_with_nvenc(self):
        _nvenc_available(self)
        nvenc = media.nvenc_cq_encode_args(FAKE_FFMPEG, 16)
        args = game_recording.convert_args(
            FAKE_FFMPEG, "a.webm", "b.mp4", retime=True,
            encode_args=nvenc["args"], gpu_decode=True)
        self.assertEqual(args[args.index("-vf") + 1],
                         "setpts=N/(60*TB),fps=60")


class _ConvertRunner:
    """Fake ffmpeg: per-attempt script of return codes.

    A failing attempt leaves a partial dst behind (like real
    FFmpeg) so the retry's partial-removal is observable:
    ``existed_at_call`` records whether dst was present when
    each attempt started."""

    def __init__(self, dst, returncodes):
        self.dst = Path(dst)
        self.returncodes = list(returncodes)
        self.calls = []
        self.existed_at_call = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        self.existed_at_call.append(self.dst.exists())
        rc = self.returncodes.pop(0) if self.returncodes else 0
        self.dst.write_bytes(b"partial" if rc else b"converted")
        return SimpleNamespace(
            returncode=rc, stderr="boom" if rc else "")


class ConvertChainTests(unittest.TestCase):
    def convert(self, runner, tmp, **kwargs):
        dst = Path(tmp) / "take.mp4"
        diag = {}
        result = game_recording.convert_game_recording(
            FAKE_FFMPEG, "take-game.webm", dst,
            runner=runner, diagnostics=diag, **kwargs)
        return result, dst, diag

    def test_nvenc_gpu_decode_first_success(self):
        _nvenc_available(self)
        with tempfile.TemporaryDirectory() as tmp:
            runner = _ConvertRunner(Path(tmp) / "take.mp4", [0])
            result, dst, diag = self.convert(runner, tmp)
            self.assertEqual(result, str(dst))
            self.assertEqual(len(runner.calls), 1)
            argv = runner.calls[0]
            self.assertIn("h264_nvenc", argv)
            self.assertIn("-hwaccel", argv)
            self.assertEqual(argv[argv.index("-cq") + 1], "16")
            self.assertEqual(diag["encoder"], "h264_nvenc")
            self.assertTrue(diag["gpu_decode"])
            self.assertEqual(diag["cq"], 16)
            self.assertEqual(diag["nvenc_profile"],
                             "p5_hq_vbr_cq18")
            self.assertGreaterEqual(diag["convert_seconds"], 0)
            self.assertEqual(len(diag["attempts"]), 1)
            self.assertTrue(diag["attempts"][0]["ok"])
            self.assertIn("seconds", diag["attempts"][0])

    def test_gpu_decode_failure_retries_nvenc_cpu_decode(self):
        _nvenc_available(self)
        with tempfile.TemporaryDirectory() as tmp:
            runner = _ConvertRunner(Path(tmp) / "take.mp4", [1, 0])
            _result, _dst, diag = self.convert(runner, tmp)
            self.assertEqual(len(runner.calls), 2)
            self.assertIn("-hwaccel", runner.calls[0])
            self.assertNotIn("-hwaccel", runner.calls[1])
            self.assertIn("h264_nvenc", runner.calls[1])
            # Partial output was removed before the retry.
            self.assertEqual(runner.existed_at_call,
                             [False, False])
            self.assertEqual(diag["encoder"], "h264_nvenc")
            self.assertFalse(diag["gpu_decode"])
            self.assertEqual(
                [a["ok"] for a in diag["attempts"]],
                [False, True])

    def test_nvenc_failure_falls_back_libx264_crf12(self):
        _nvenc_available(self)
        with tempfile.TemporaryDirectory() as tmp:
            runner = _ConvertRunner(
                Path(tmp) / "take.mp4", [1, 1, 0])
            _result, _dst, diag = self.convert(runner, tmp)
            self.assertEqual(len(runner.calls), 3)
            argv = runner.calls[2]
            self.assertIn("libx264", argv)
            self.assertEqual(argv[argv.index("-crf") + 1], "12")
            self.assertNotIn("-hwaccel", argv)
            self.assertEqual(diag["encoder"], "libx264")
            self.assertEqual(
                [a["encoder"] for a in diag["attempts"]],
                ["h264_nvenc", "h264_nvenc", "libx264"])

    def test_unavailable_goes_straight_libx264(self):
        _nvenc_unavailable(self, reason="no gpu (mock)")
        with tempfile.TemporaryDirectory() as tmp:
            runner = _ConvertRunner(Path(tmp) / "take.mp4", [0])
            _result, _dst, diag = self.convert(runner, tmp)
            self.assertEqual(len(runner.calls), 1)
            self.assertIn("libx264", runner.calls[0])
            self.assertEqual(diag["encoder"], "libx264")
            self.assertEqual(diag["nvenc_unavailable_reason"],
                             "no gpu (mock)")

    def test_cpu_encoder_never_probes(self):
        with mock.patch.object(
                media, "probe_nvenc",
                side_effect=AssertionError("must not probe")):
            with tempfile.TemporaryDirectory() as tmp:
                runner = _ConvertRunner(
                    Path(tmp) / "take.mp4", [0])
                _result, _dst, diag = self.convert(
                    runner, tmp, encoder="cpu")
                self.assertEqual(diag["encoder"], "libx264")
                self.assertEqual(len(runner.calls), 1)

    def test_all_fail_raises_with_attempt_record(self):
        _nvenc_available(self)
        with tempfile.TemporaryDirectory() as tmp:
            runner = _ConvertRunner(
                Path(tmp) / "take.mp4", [1, 1, 1])
            diag = {}
            with self.assertRaises(
                    game_recording.GameRecordingError) as ctx:
                game_recording.convert_game_recording(
                    FAKE_FFMPEG, "take-game.webm",
                    Path(tmp) / "take.mp4",
                    runner=runner, diagnostics=diag)
            self.assertEqual(len(runner.calls), 3)
            self.assertFalse((Path(tmp) / "take.mp4").exists())
            for record in (diag, ctx.exception.diagnostics):
                self.assertEqual(len(record["attempts"]), 3)
                self.assertGreaterEqual(
                    record["convert_seconds"], 0)
                self.assertTrue(record["retime"] is False)

    def test_preexisting_dst_never_deleted_or_retried(self):
        _nvenc_available(self)
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "take.mp4"
            dst.write_bytes(b"keep-me")
            runner = _ConvertRunner(dst, [1, 0])
            with self.assertRaises(
                    game_recording.GameRecordingError):
                game_recording.convert_game_recording(
                    FAKE_FFMPEG, "take-game.webm", dst,
                    runner=runner)
            self.assertEqual(len(runner.calls), 1)
            # Fake runner overwrote it; the point is convert
            # itself did not unlink-and-retry into it.
            self.assertEqual(runner.existed_at_call, [True])

    def test_bad_encoder_rejected(self):
        with self.assertRaises(ValueError):
            game_recording.convert_game_recording(
                FAKE_FFMPEG, "a.webm", "b.mp4", encoder="vaapi")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class ConvertRealFallbackTests(unittest.TestCase):
    def test_real_libx264_fallback_when_nvenc_unavailable(self):
        _nvenc_unavailable(self)
        with tempfile.TemporaryDirectory() as tmp:
            webm = Path(tmp) / "take-game.webm"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-v", "error", "-y",
                 "-f", "lavfi", "-i",
                 "testsrc2=size=640x360:rate=60:duration=0.5",
                 "-c:v", "libvpx", "-b:v", "400k", "-an",
                 str(webm)],
                check=True, capture_output=True, timeout=300)
            dst = Path(tmp) / "take.mp4"
            diag = {}
            game_recording.convert_game_recording(
                "ffmpeg", webm, dst, diagnostics=diag)
            self.assertTrue(dst.is_file())
            self.assertGreater(dst.stat().st_size, 0)
            self.assertEqual(diag["encoder"], "libx264")
            self.assertGreater(diag["convert_seconds"], 0)


class _CompositeRunner:
    def __init__(self, returncodes):
        self.returncodes = list(returncodes)
        self.calls = []
        self.existed_at_call = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        out = Path(cmd[-1])
        self.existed_at_call.append(out.exists())
        rc = self.returncodes.pop(0) if self.returncodes else 0
        out.write_bytes(b"partial" if rc else b"composite")
        return SimpleNamespace(
            returncode=rc, stderr=b"boom" if rc else b"")


class CompositeChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.takes = []
        for i in range(4):
            take = root / f"take{i}.mp4"
            take.write_bytes(b"take")
            self.takes.append(take)
        self.windows = slice_windows(3.0, [2.0], 4)
        self.out = root / "composite.mp4"

    def test_nvenc_cq18_first_success(self):
        _nvenc_available(self)
        runner = _CompositeRunner([0])
        result = composite_take(
            FAKE_FFMPEG, self.takes, self.windows, self.out,
            runner=runner)
        self.assertEqual(len(runner.calls), 1)
        argv = runner.calls[0]
        self.assertIn("h264_nvenc", argv)
        self.assertEqual(argv[argv.index("-cq") + 1], "18")
        self.assertNotIn("-crf", argv)
        self.assertEqual(argv.count("-pix_fmt"), 1)
        self.assertEqual(result["encoder"], "h264_nvenc")
        self.assertEqual(result["cq"], 18)
        self.assertEqual(result["nvenc_profile"],
                         "p5_hq_vbr_cq18")
        self.assertGreaterEqual(result["composite_seconds"], 0)
        self.assertEqual(result["frames"], 180)
        self.assertEqual(len(result["attempts"]), 1)

    def test_nvenc_failure_falls_back_libx264_crf14(self):
        _nvenc_available(self)
        runner = _CompositeRunner([1, 0])
        result = composite_take(
            FAKE_FFMPEG, self.takes, self.windows, self.out,
            runner=runner)
        self.assertEqual(len(runner.calls), 2)
        argv = runner.calls[1]
        self.assertIn("libx264", argv)
        self.assertEqual(argv[argv.index("-crf") + 1], "14")
        self.assertEqual(runner.existed_at_call, [False, False])
        self.assertEqual(result["encoder"], "libx264")
        self.assertIsNone(result["cq"])
        self.assertEqual([a["ok"] for a in result["attempts"]],
                         [False, True])

    def test_unavailable_goes_straight_libx264(self):
        _nvenc_unavailable(self, reason="no gpu (mock)")
        runner = _CompositeRunner([0])
        result = composite_take(
            FAKE_FFMPEG, self.takes, self.windows, self.out,
            runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertIn("libx264", runner.calls[0])
        self.assertEqual(result["encoder"], "libx264")
        self.assertEqual(result["nvenc_unavailable_reason"],
                         "no gpu (mock)")

    def test_cpu_encoder_never_probes(self):
        with mock.patch.object(
                media, "probe_nvenc",
                side_effect=AssertionError("must not probe")):
            runner = _CompositeRunner([0])
            result = composite_take(
                FAKE_FFMPEG, self.takes, self.windows, self.out,
                encoder="cpu", runner=runner)
            self.assertEqual(result["encoder"], "libx264")

    def test_all_fail_raises_no_partial(self):
        _nvenc_available(self)
        runner = _CompositeRunner([1, 1])
        with self.assertRaises(PlanError):
            composite_take(
                FAKE_FFMPEG, self.takes, self.windows, self.out,
                runner=runner)
        self.assertFalse(self.out.exists())
        self.assertEqual(len(runner.calls), 2)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class CompositeRealFallbackTests(unittest.TestCase):
    def test_real_libx264_composite_when_nvenc_unavailable(self):
        _nvenc_unavailable(self)
        # The mock keys on FAKE_FFMPEG for cache hygiene, but
        # probe_nvenc itself is mocked for every ffmpeg path.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            takes = []
            for i, color in enumerate(
                    ("red", "green", "blue", "yellow")):
                take = root / f"take{i}.mp4"
                subprocess.run(
                    ["ffmpeg", "-hide_banner", "-v", "error",
                     "-f", "lavfi", "-i",
                     f"color=c={color}:size=640x360:rate=60"
                     ":duration=3",
                     "-c:v", "libx264", "-pix_fmt", "yuv420p",
                     str(take)],
                    check=True, capture_output=True, timeout=300)
                takes.append(take)
            out = root / "composite.mp4"
            result = composite_take(
                "ffmpeg", takes, slice_windows(3.0, [2.0], 4),
                out, width=640, height=360)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)
            self.assertEqual(result["encoder"], "libx264")
            self.assertEqual(result["frames"], 180)
            self.assertGreater(result["composite_seconds"], 0)


class ExtraAnglesCapTests(unittest.TestCase):
    def test_cap_is_three_priority_order_kept(self):
        self.assertEqual(MAX_EXTRA_ANGLES, 3)
        for style in ("lolnam_cinema", "third", "cinema_top"):
            keys = [a["key"] for a in extra_angles(style)]
            self.assertEqual(keys, ["opposite", "low", "top"],
                             style)

    def test_finale_spiral_opposite_low(self):
        keys = [a["key"] for a in extra_angles(
            "lolnam_cinema", is_finale=True)]
        self.assertEqual(keys, ["spiral", "opposite", "low"])

    def test_approved_filter_still_caps_at_three(self):
        keys = [a["key"] for a in extra_angles(
            "lolnam_cinema", ["third"])]
        self.assertEqual(keys, ["low", "side_lr", "side_rl"])
        self.assertEqual(extra_angles("third", []), [])

    def test_explicit_limit_still_honoured(self):
        self.assertEqual(
            len(extra_angles("lolnam_cinema", limit=20)), 12)
        self.assertEqual(
            len(extra_angles("lolnam_cinema", limit=1)), 1)


class SliceWindowsThreeAnglesTests(unittest.TestCase):
    def assert_tiles(self, windows, duration):
        self.assertEqual(windows[0]["start"], 0.0)
        self.assertAlmostEqual(windows[-1]["end"], duration)
        total = 0.0
        for prev, nxt in zip(windows, windows[1:]):
            self.assertAlmostEqual(prev["end"], nxt["start"])
            self.assertLess(prev["start"], prev["end"])
            total += prev["end"] - prev["start"]
        total += windows[-1]["end"] - windows[-1]["start"]
        self.assertAlmostEqual(total, duration)

    def test_tiles_exactly_no_coverage_gap(self):
        cases = [
            (3.0, [2.0], False), (9.0, [4.5], False),
            (9.0, [4.5], True), (4.2, [], False),
            (6.0, [2.0, 2.5, 5.9], False),
            (12.0, [3.0, 8.0], False), (2.0, [1.0], False),
            (15.0, [7.5], True), (5.0, [0.3], False),
            (5.0, [4.8], False),
        ]
        for duration, kills, finale in cases:
            with self.subTest(duration=duration, kills=kills,
                              finale=finale):
                windows = slice_windows(
                    duration, kills, 1 + MAX_EXTRA_ANGLES,
                    finale=finale)
                self.assert_tiles(windows, duration)
                self.assertTrue(all(
                    0 <= w["angle"] <= MAX_EXTRA_ANGLES
                    for w in windows))

    def test_kill_window_stays_normal_take(self):
        windows = slice_windows(9.0, [4.5], 4)
        for t in (3.9, 4.5, 5.09):
            window = [w for w in windows
                      if w["start"] <= t < w["end"]][0]
            self.assertEqual(window["angle"], 0, t)

    def test_all_three_extras_show_on_long_shot(self):
        windows = slice_windows(9.0, [4.5], 4)
        self.assertEqual({w["angle"] for w in windows},
                         {0, 1, 2, 3})

    def test_finale_post_kill_stays_one_take(self):
        windows = slice_windows(9.0, [4.5], 4, finale=True)
        post = [w for w in windows if w["end"] > 4.5]
        self.assertTrue(all(w["angle"] == 0 for w in post))
        self.assert_tiles(windows, 9.0)


class _ProbeRunner:
    """Fake ffprobe: header answer, then count answer."""

    def __init__(self, header, counted=None):
        self.header = header
        self.counted = counted
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        payload = self.counted if "-count_frames" in args \
            else self.header
        return SimpleNamespace(
            returncode=0, stderr="",
            stdout=__import__("json").dumps(payload))


def _probe_payload(*, frames_key=None, frames=None,
                   duration=2.0, rate="60/1", width=1920,
                   height=1080, codec="h264"):
    stream = {"codec_name": codec, "width": width,
              "height": height, "avg_frame_rate": rate}
    if frames_key:
        stream[frames_key] = str(frames)
    return {"streams": [stream],
            "format": {"duration": str(duration)}}


class ProbeHeaderFramesTests(unittest.TestCase):
    def probe(self, runner, expected=2.0):
        return game_recording.probe_game_recording(
            "take.mp4", "ffprobe", expected_seconds=expected,
            runner=runner)

    def test_consistent_header_skips_count_decode(self):
        runner = _ProbeRunner(_probe_payload(
            frames_key="nb_frames", frames=120))
        evidence = self.probe(runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertNotIn("-count_frames", runner.calls[0])
        self.assertEqual(evidence["frames"], 120)
        self.assertEqual(evidence["frames_source"],
                         "header_nb_frames")
        self.assertEqual(evidence["header_nb_frames"], 120)
        self.assertIn("probe_seconds", evidence)
        self.assertFalse(evidence["retime_required"])

    def test_retime_shape_header_trusted(self):
        # fix64: timestamps stretched ~3.8x is no longer a
        # trusted retime shape; the header is not trusted, the
        # exact count runs, and the take is discarded
        # (duration_ratio outside 1.0+-2%).
        from montage_studio.game_recording import (
            GameRecordingProbeError)
        runner = _ProbeRunner(
            _probe_payload(frames_key="nb_frames", frames=120,
                           duration=7.6, rate="300/19"),
            _probe_payload(frames_key="nb_read_frames",
                           frames=120, duration=7.6,
                           rate="300/19"))
        with self.assertRaises(GameRecordingProbeError):
            self.probe(runner)
        self.assertEqual(len(runner.calls), 2)

    def test_missing_header_frames_falls_back_to_count(self):
        # WebM shape: no nb_frames at all.
        runner = _ProbeRunner(
            _probe_payload(codec="vp9"),
            _probe_payload(frames_key="nb_read_frames",
                           frames=120, codec="vp9"))
        evidence = self.probe(runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertIn("-count_frames", runner.calls[1])
        self.assertEqual(evidence["frames_source"],
                         "count_frames")
        self.assertIsNone(evidence["header_nb_frames"])

    def test_inconsistent_header_falls_back_to_count(self):
        # Header claims 120 frames but duration*rate says 60.
        runner = _ProbeRunner(
            _probe_payload(frames_key="nb_frames", frames=120,
                           duration=1.0),
            _probe_payload(frames_key="nb_read_frames",
                           frames=120))
        evidence = self.probe(runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(evidence["frames_source"],
                         "count_frames")

    def test_failing_header_never_rejects_without_count(self):
        # Header would fail the gate (60 vs expected 120);
        # exact count proves the take good.
        runner = _ProbeRunner(
            _probe_payload(frames_key="nb_frames", frames=60,
                           duration=1.0),
            _probe_payload(frames_key="nb_read_frames",
                           frames=120))
        evidence = self.probe(runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(evidence["frames"], 120)

    def test_count_still_gates_exactly(self):
        runner = _ProbeRunner(
            _probe_payload(codec="vp9"),
            _probe_payload(frames_key="nb_read_frames",
                           frames=60, duration=1.0, codec="vp9"))
        with self.assertRaises(
                game_recording.GameRecordingProbeError) as ctx:
            self.probe(runner)
        self.assertEqual(
            ctx.exception.evidence["frames_source"],
            "count_frames")
        self.assertEqual(ctx.exception.evidence["frames"], 60)


class DuplicateCheckHookTests(unittest.TestCase):
    def test_convert_args_opt_in_only(self):
        plain = game_recording.convert_args(
            "ffmpeg", "a.webm", "b.mp4")
        self.assertNotIn("freezedetect", " ".join(plain))
        self.assertEqual(plain[plain.index("-v") + 1], "error")
        args = game_recording.convert_args(
            "ffmpeg", "a.webm", "b.mp4", duplicate_check=True)
        vf = args[args.index("-vf") + 1]
        self.assertIn("freezedetect=n=0.002:d=0.01", vf)
        self.assertEqual(args[args.index("-v") + 1], "info")
        self.assertIn("-nostats", args)

    def test_parse_freezedetect(self):
        stderr = (
            "[freezedetect] lavfi.freezedetect.freeze_start: 1\n"
            "[freezedetect] lavfi.freezedetect."
            "freeze_duration: 1\n"
            "[freezedetect] lavfi.freezedetect.freeze_end: 2\n"
            "[freezedetect] lavfi.freezedetect."
            "freeze_duration: 0.016667\n")
        got = game_recording.parse_freezedetect(stderr)
        self.assertEqual(got["duplicate_frames_est"], 61)
        self.assertEqual(got["freeze_intervals"], 2)
        self.assertFalse(got["equivalent_to_take_qa"])
        self.assertIsNone(game_recording.parse_freezedetect(""))
        self.assertIsNone(
            game_recording.parse_freezedetect("boom"))

    def test_convert_records_estimate_when_opted_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "take.mp4"

            def runner(args, **kwargs):
                self.assertIn("freezedetect", " ".join(args))
                dst.write_bytes(b"converted")
                return SimpleNamespace(
                    returncode=0,
                    stderr="freeze_duration: 0.5\n")

            diag = {}
            game_recording.convert_game_recording(
                "ffmpeg", "take-game.webm", dst, runner=runner,
                encoder="cpu", diagnostics=diag,
                duplicate_check=True)
            self.assertEqual(
                diag["duplicate_qa"]["duplicate_frames_est"], 30)
            self.assertFalse(
                diag["duplicate_qa"]["equivalent_to_take_qa"])


if __name__ == "__main__":
    unittest.main()
