"""fix56 P0: game-recording evidence, retime rescue, breaker.

0153: 16/16 game-side takes failed "duration mismatch"
(~3.8x) and probe discarded frames/fps/codec, the failed
webm was overwritten, completion evidence was lost, and the
same failure was retried 16 times.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from montage_studio import game_recording, live_capture


def _make_webm(path, *, rate, frames):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i",
         f"testsrc2=size=1920x1080:rate={rate}",
         "-frames:v", str(frames),
         "-c:v", "libvpx", "-b:v", "400k", "-an", str(path)],
        check=True, capture_output=True, timeout=300)


def _make_mp4(path, seconds=2.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i",
         f"testsrc2=size=1920x1080:rate=60:duration={seconds}",
         "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
         str(path)], check=True, capture_output=True, timeout=300)


class ProbeEvidenceTests(unittest.TestCase):
    def test_stretched_duration_frames_ok_is_retime_rescue(self):
        # 120 frames stamped at 16fps = 7.5s; expected 2.0s.
        with tempfile.TemporaryDirectory() as tmp:
            webm = Path(tmp) / "take-game.webm"
            _make_webm(webm, rate=16, frames=120)
            ev = game_recording.probe_game_recording(
                webm, "ffprobe", expected_seconds=2.0)
            self.assertTrue(ev["retime_required"])
            self.assertEqual(ev["frames"], 120)
            self.assertGreater(ev["duration"], 7.0)
            self.assertLess(ev["fps"], 20)
            self.assertEqual(ev["expected_frames"], 120)
            self.assertTrue(game_recording.retime_eligible(ev))

    def test_frames_far_off_still_fails_with_all_evidence(self):
        # 240 frames for a 2.0s/120-frame expectation: the
        # "frames themselves are ~2x" case must NOT rescue.
        with tempfile.TemporaryDirectory() as tmp:
            webm = Path(tmp) / "take-game.webm"
            _make_webm(webm, rate=16, frames=240)
            with self.assertRaises(
                    game_recording.GameRecordingProbeError) as ctx:
                game_recording.probe_game_recording(
                    webm, "ffprobe", expected_seconds=2.0)
            exc = ctx.exception
            self.assertIsInstance(exc, ValueError)
            ev = exc.evidence
            self.assertEqual(ev["frames"], 240)
            self.assertEqual(ev["expected_frames"], 120)
            self.assertEqual(ev["expected_seconds"], 2.0)
            self.assertIn("codec", ev)
            self.assertIn("fps", ev)
            self.assertIn("duration", ev)
            msg = str(exc)
            for token in ("frames=240", "fps=", "codec=",
                          "期待", "長さが違います"):
                self.assertIn(token, msg)
            self.assertEqual(exc.diagnostics["probe"], ev)

    def test_normal_take_passes_without_retime(self):
        with tempfile.TemporaryDirectory() as tmp:
            webm = Path(tmp) / "take-game.webm"
            _make_webm(webm, rate=60, frames=120)
            ev = game_recording.probe_game_recording(
                webm, "ffprobe", expected_seconds=2.0)
            self.assertFalse(ev["retime_required"])
            self.assertEqual(ev["frames"], 120)

    def test_short_duration_frames_ok_not_rescued(self):
        # Only "duration long" rescues; short is another bug.
        ev = {"frames": 120, "expected_frames": 120,
              "duration": 1.0, "expected_seconds": 2.0}
        self.assertFalse(game_recording.retime_eligible(ev))
        # fix64: stretched duration (ratio outside 1.0+-2%) is
        # never retime-rescued; the take is discarded and
        # conventional filming takes over (2144 glitch root).
        ev["duration"] = 7.6
        self.assertFalse(game_recording.retime_eligible(ev))
        ev["frames"] = 123  # +2.5% > 2%
        self.assertFalse(game_recording.retime_eligible(ev))
        ev["frames"] = 122  # within 2% of 120 (2.4)
        self.assertFalse(game_recording.retime_eligible(ev))


class RetimeConvertTests(unittest.TestCase):
    def test_convert_args_retime_filter(self):
        plain = game_recording.convert_args("ffmpeg", "a.webm", "b.mp4")
        self.assertNotIn("-vf", plain)
        args = game_recording.convert_args(
            "ffmpeg", "a.webm", "b.mp4", retime=True)
        vf = args[args.index("-vf") + 1]
        # N=0 -> t=0 keeps the sync/start frame.
        self.assertEqual(vf, "setpts=N/(60*TB),fps=60")
        self.assertEqual(args[args.index("-crf") + 1], "12")

    def test_retime_convert_restores_60fps_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            webm = Path(tmp) / "take-game.webm"
            mp4 = Path(tmp) / "take.mp4"
            _make_webm(webm, rate=16, frames=120)
            ev = game_recording.probe_game_recording(
                webm, "ffprobe", expected_seconds=2.0)
            self.assertTrue(ev["retime_required"])
            game_recording.convert_game_recording(
                "ffmpeg", webm, mp4, retime=True)
            out = game_recording.probe_game_recording(
                mp4, "ffprobe", expected_seconds=2.0)
            self.assertFalse(out["retime_required"])
            self.assertAlmostEqual(out["duration"], 2.0, delta=0.35)
            self.assertAlmostEqual(out["frames"], 120, delta=12)
            self.assertAlmostEqual(out["fps"], 60, delta=1.0)


class PreserveFailedWebmTests(unittest.TestCase):
    def test_one_failed_webm_kept_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            webm = Path(tmp) / "shot-001-capture-game.webm"
            webm.write_bytes(b"first-evidence")
            kept = game_recording.preserve_failed_webm(webm)
            self.assertTrue(kept.endswith("-game-failed.webm"))
            self.assertEqual(Path(kept).read_bytes(),
                             b"first-evidence")
            self.assertFalse(webm.exists())
            # Next take fails too: first evidence survives.
            webm.write_bytes(b"second")
            kept2 = game_recording.preserve_failed_webm(webm)
            self.assertEqual(kept2, kept)
            self.assertEqual(Path(kept).read_bytes(),
                             b"first-evidence")
            self.assertTrue(webm.exists())  # caller deletes it

    def test_missing_or_empty_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(game_recording.preserve_failed_webm(
                Path(tmp) / "nope-game.webm"))
            empty = Path(tmp) / "x-game.webm"
            empty.write_bytes(b"")
            self.assertIsNone(
                game_recording.preserve_failed_webm(empty))


class CircuitBreakerTests(unittest.TestCase):
    def test_three_same_reason_opens_despite_numbers(self):
        breaker = game_recording.GameRecordingCircuitBreaker()
        for secs in ("14.55", "18.69", "15.01"):
            opened = breaker.record_failure(
                f"ゲーム側録画の長さが違います: {secs}秒（期待 4.08秒）")
        self.assertTrue(opened)
        self.assertTrue(breaker.open)
        self.assertEqual(breaker.consecutive, 3)
        self.assertEqual(breaker.diagnostics["failure_category"],
                         "duration_mismatch")

    def test_success_and_new_category_reset_streak(self):
        breaker = game_recording.GameRecordingCircuitBreaker()
        breaker.record_failure("ゲーム側録画の長さが違います: 9秒")
        breaker.record_failure("ゲーム側録画の長さが違います: 8秒")
        breaker.record_success()
        self.assertEqual(breaker.consecutive, 0)
        breaker.record_failure("ゲーム側録画の長さが違います: 9秒")
        breaker.record_failure("ゲーム側録画の解像度が違います: 1280x720")
        self.assertFalse(breaker.open)
        self.assertEqual(breaker.consecutive, 1)


class CompletionEvidenceTests(unittest.TestCase):
    def test_timeout_keeps_wait_basis_bytes(self):
        class Api:
            def get(self, path):
                return {"recording": True}

            def post(self, path, body):
                return {}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "take.webm"
            out.write_bytes(b"x" * 1234)
            session = game_recording.GameRecordingSession(
                Api(), env={})
            ticks = iter([0.0, 0.1, 99.0])
            with self.assertRaises(
                    game_recording.GameRecordingError) as ctx:
                session.wait_finished(
                    out, timeout=1, poll_seconds=0,
                    sleep=lambda _s: None,
                    clock=lambda: next(ticks))
            diag = ctx.exception.diagnostics
            self.assertEqual(diag["completion_basis"], "timeout")
            self.assertEqual(diag["output_bytes"], 1234)
            self.assertGreater(diag["wait_seconds"], 1)
            self.assertEqual(session.diagnostics["output_bytes"],
                             1234)

    def test_record_failure_diag_has_completion_keys(self):
        class Api:
            def get(self, path):
                return {"recording": False}

            def post(self, path, body):
                if body.get("recording"):
                    raise RuntimeError("refused")
                return {}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "take.webm"
            with self.assertRaises(
                    game_recording.GameRecordingError) as ctx:
                game_recording.record_game_take(
                    Api(), out, 10.0, 12.0)
            diag = ctx.exception.diagnostics
            for key in ("wait_seconds", "completion_basis",
                        "output_bytes", "expected_seconds",
                        "output"):
                self.assertIn(key, diag)


def _req():
    return SimpleNamespace(
        shot_id="shot-001", start=100.0, end=102.0,
        expected_frames=120,
        kills=[SimpleNamespace(time=101.0, role="kill")])


def _patched_record_side(tmp, *, probe_side, convert_side):
    raw = Path(tmp) / "shot-001-capture.mp4"

    def fake_record(api, output, start, end, **kw):
        Path(output).write_bytes(b"webm-evidence")
        return {"status": "finished", "wait_seconds": 9.5,
                "completion_basis": "client_reported_finished",
                "output_bytes": 13}

    patches = [
        mock.patch.object(live_capture, "_build_take_sequence",
                          return_value=({"cameraPosition": []}, {})),
        mock.patch("montage_studio.sequence_capture.post_sequence",
                   return_value=None),
        mock.patch("montage_studio.sequence_capture.clear_sequence",
                   return_value=None),
        mock.patch("montage_studio.sequence_capture.sequence_enabled",
                   return_value=True),
        mock.patch("montage_studio.game_recording.record_game_take",
                   side_effect=fake_record),
        mock.patch("montage_studio.game_recording.probe_game_recording",
                   side_effect=probe_side),
        mock.patch("montage_studio.game_recording.convert_game_recording",
                   side_effect=convert_side),
        mock.patch.object(live_capture, "_restore_manual_camera",
                          return_value=None),
    ]
    return raw, patches


class RecordGameSideFix56Tests(unittest.TestCase):
    def test_failure_preserves_webm_and_diagnostics(self):
        evidence = {"duration": 15.2, "frames": 930, "fps": 16.0,
                    "codec": "vp8", "expected_seconds": 2.0,
                    "expected_frames": 120}

        def bad_probe(webm, ffprobe, expected_seconds):
            raise game_recording.GameRecordingProbeError(
                "ゲーム側録画の長さが違います: 15.20秒（期待 2.00秒）"
                " frames=930 fps=16.000 codec=vp8",
                evidence=evidence)

        with tempfile.TemporaryDirectory() as tmp:
            raw, patches = _patched_record_side(
                tmp, probe_side=bad_probe,
                convert_side=lambda *a, **k: None)
            for patch in patches:
                patch.start()
            try:
                with self.assertRaises(ValueError) as ctx:
                    live_capture._record_game_side(
                        object(), object(), object(), _req(), raw,
                        None, lambda _s: None, "ffmpeg", "ffprobe")
            finally:
                for patch in patches:
                    patch.stop()
            diag = ctx.exception.game_recording_diagnostics
            self.assertEqual(diag["probe"], evidence)
            self.assertEqual(diag["wait_seconds"], 9.5)
            self.assertEqual(diag["completion_basis"],
                             "client_reported_finished")
            self.assertEqual(diag["output_bytes"], 13)
            self.assertEqual(diag["failure_category"],
                             "duration_mismatch")
            failed = Path(diag["failed_webm"])
            self.assertTrue(failed.name.endswith("-game-failed.webm"))
            self.assertEqual(failed.read_bytes(), b"webm-evidence")
            self.assertFalse(
                (Path(tmp) / "shot-001-capture-game.webm").exists())

    def test_retime_success_and_duplicate_target_recorded(self):
        evidence = {"duration": 7.5, "frames": 120, "fps": 16.0,
                    "codec": "vp8", "expected_seconds": 2.0,
                    "expected_frames": 120, "retime_required": True}
        seen = {}

        def fake_convert(ffmpeg, src, dst, retime=False):
            seen["retime"] = retime
            _make_mp4(dst, 2.0)
            return str(dst)

        with tempfile.TemporaryDirectory() as tmp:
            raw, patches = _patched_record_side(
                tmp, probe_side=lambda *a, **k: dict(evidence),
                convert_side=fake_convert)
            for patch in patches:
                patch.start()
            try:
                info = live_capture._record_game_side(
                    object(), object(), object(), _req(), raw,
                    None, lambda _s: None, "ffmpeg", "ffprobe")
            finally:
                for patch in patches:
                    patch.stop()
            self.assertTrue(seen["retime"])
            diag = info["game_recording"]
            self.assertTrue(diag["retime_applied"])
            self.assertEqual(diag["probe"]["duration"], 7.5)
            # Duplicate target <0.5% in QA + diagnostics.
            self.assertEqual(game_recording.DUPLICATE_TARGET_RATIO,
                             0.005)
            self.assertEqual(info["duplicate_target_ratio"], 0.005)
            self.assertIn("duplicate_within_target", info)
            self.assertEqual(diag["duplicate_target_ratio"], 0.005)
            self.assertIn("duplicate_within_target", diag)
            self.assertEqual(
                info["duplicate_qa"]["duplicate_target_ratio"],
                0.005)
            self.assertIn("self_score", info)
            self.assertIn("passed", info["self_score"])
            self.assertEqual(info["kill_frames_in_take"], [60])
            self.assertEqual(diag["self_score"],
                             info["self_score"])


class SelfScorerTests(unittest.TestCase):
    def test_perfect_take_passes(self):
        score = game_recording.score_game_recording_take(
            frames=120, expected_frames=120, fps=60,
            duplicate_ratio=0.001, width=1920, height=1080,
            duration=2.0, expected_seconds=2.0,
            audio_seconds=2.0)
        self.assertTrue(score["passed"])
        self.assertEqual(score["score_out_of_10"], 10.0)
        self.assertFalse(score["regenerate_recommended"])
        self.assertIn("occupancy", score["not_measured"])

    def test_duplicate_miss_recommends_regeneration(self):
        score = game_recording.score_game_recording_take(
            frames=120, expected_frames=120, fps=60,
            duplicate_ratio=0.30, width=1920, height=1080,
            duration=2.0, expected_seconds=2.0,
            audio_seconds=2.0)
        self.assertFalse(score["passed"])
        self.assertIn("duplicate_ratio", score["failures"])
        self.assertTrue(score["regenerate_recommended"])
        self.assertLess(score["score_out_of_10"], 10.0)

    def test_systematic_miss_no_regeneration(self):
        score = game_recording.score_game_recording_take(
            frames=930, expected_frames=120, fps=16,
            width=1920, height=1080, duration=15.2,
            expected_seconds=2.0)
        self.assertFalse(score["passed"])
        self.assertFalse(score["regenerate_recommended"])


def _scored_info(dup, marker):
    score = game_recording.score_game_recording_take(
        frames=120, expected_frames=120, fps=60,
        duplicate_ratio=dup, width=1920, height=1080,
        duration=2.0, expected_seconds=2.0, audio_seconds=2.0)
    return {"self_score": score,
            "duplicate_qa": {"duplicate_ratio": dup},
            "game_recording": {"status": "used", "marker": marker}}


class RegenerationTests(unittest.TestCase):
    def _run(self, tmp, side_effect, **kw):
        raw = Path(tmp) / "shot-001-capture.mp4"
        with mock.patch.object(
                live_capture, "_record_game_side",
                side_effect=side_effect) as mocked:
            info = live_capture._record_game_side_scored(
                object(), object(), object(), _req(), raw, None,
                lambda _s: None, "ffmpeg", "ffprobe", **kw)
        return raw, info, mocked

    def test_one_regeneration_keeps_better(self):
        calls = []

        def fake(api, player, tpl, req, raw, *a, **k):
            calls.append(1)
            raw.write_bytes(b"take%d" % len(calls))
            raw.with_suffix(".wav").write_bytes(b"wav")
            return _scored_info(0.30 if len(calls) == 1 else 0.001,
                                len(calls))

        with tempfile.TemporaryDirectory() as tmp:
            state = {"regenerations": 0, "max": 3}
            raw, info, mocked = self._run(
                tmp, fake, regen_state=state)
            self.assertEqual(mocked.call_count, 2)
            self.assertEqual(raw.read_bytes(), b"take2")
            regen = info["game_recording"]["regeneration"]
            self.assertEqual(regen["kept_attempt"], 2)
            self.assertEqual(state["regenerations"], 1)
            self.assertFalse(
                (Path(tmp) / "shot-001-capture-game-attempt1.mp4")
                .exists())

    def test_worse_or_failed_regeneration_restores_first(self):
        for second in ("worse", "fail"):
            calls = []

            def fake(api, player, tpl, req, raw, *a, **k):
                calls.append(1)
                if len(calls) == 2 and second == "fail":
                    raise ValueError("長さが違います")
                raw.write_bytes(b"take%d" % len(calls))
                raw.with_suffix(".wav").write_bytes(b"wav")
                return _scored_info(
                    0.30 if len(calls) == 1 else 0.40, len(calls))

            with tempfile.TemporaryDirectory() as tmp:
                raw, info, mocked = self._run(tmp, fake)
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(raw.read_bytes(), b"take1")
                regen = info["game_recording"]["regeneration"]
                self.assertEqual(regen["kept_attempt"], 1)

    def test_breaker_open_and_cap_skip_regeneration(self):
        def fake(api, player, tpl, req, raw, *a, **k):
            raw.write_bytes(b"take1")
            raw.with_suffix(".wav").write_bytes(b"wav")
            return _scored_info(0.30, 1)

        breaker = game_recording.GameRecordingCircuitBreaker()
        for _ in range(3):
            breaker.record_failure("長さが違います: 9秒")
        with tempfile.TemporaryDirectory() as tmp:
            raw, info, mocked = self._run(
                tmp, fake, breaker=breaker)
            self.assertEqual(mocked.call_count, 1)
            self.assertEqual(
                info["game_recording"]["regeneration"]
                ["skipped_reason"], "circuit_breaker_open")
        with tempfile.TemporaryDirectory() as tmp:
            raw, info, mocked = self._run(
                tmp, fake,
                regen_state={"regenerations": 3, "max": 3})
            self.assertEqual(mocked.call_count, 1)
            self.assertEqual(
                info["game_recording"]["regeneration"]
                ["skipped_reason"], "session_regeneration_cap")

    def test_passing_take_never_regenerates(self):
        def fake(api, player, tpl, req, raw, *a, **k):
            raw.write_bytes(b"take1")
            raw.with_suffix(".wav").write_bytes(b"wav")
            return _scored_info(0.001, 1)

        with tempfile.TemporaryDirectory() as tmp:
            raw, info, mocked = self._run(tmp, fake)
            self.assertEqual(mocked.call_count, 1)


if __name__ == "__main__":
    unittest.main()
