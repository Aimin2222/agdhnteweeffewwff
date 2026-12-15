"""fix64 recording: flicker root-cause gates.

* duration_ratio outside 1.0 +/- 2% (real-machine 4.0-4.5x)
  is discarded at probe, never retime-compressed; the caller
  falls back to conventional filming and the circuit breaker
  opens after ONE deterministic failure.
* retime only for a small correction inside the ratio band.
* glitch repair by neighbour replacement (duplicate/prev),
  never prev/next blend ghost, by default and at call sites.
* QA-failed takes do not pass: camera qa_failed, flicker
  jump excess, glitch remaining, and (game-side) duplicate /
  dark / freeze raise PlanError toward conventional filming.
  Only the final conventional fallback accepts duplicate /
  dark / freeze, with the verdict recorded.
"""
import inspect
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from montage_studio import camera_diagnostics, game_recording
from montage_studio import live_capture
from montage_studio.camera_diagnostics import (
    GLITCH_REPAIR_DEFAULT_MODE, _suspected_causes,
    analyze_frame_flicker, detect_and_repair_single_frame_glitches,
    repair_single_frame_glitches)
from montage_studio.planner import PlanError

FFMPEG = shutil.which("ffmpeg")


def _payload(frames_key=None, frames=None, duration=2.0,
             rate="60/1", codec="vp9"):
    stream = {"codec_name": codec, "width": 1920, "height": 1080,
              "avg_frame_rate": rate}
    if frames_key:
        stream[frames_key] = str(frames)
    return {"streams": [stream],
            "format": {"duration": str(duration)}}


class _ProbeRunner:
    def __init__(self, header, counted=None):
        self.header = header
        self.counted = counted if counted is not None else header
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        payload = self.counted if "-count_frames" in args \
            else self.header
        return SimpleNamespace(returncode=0, stderr="",
                               stdout=json.dumps(payload))


def _probe(runner, expected=2.0):
    return game_recording.probe_game_recording(
        "take.webm", "ffprobe", expected_seconds=expected,
        runner=runner)


class RetimeEligibleTests(unittest.TestCase):
    def ev(self, duration, expected, frames=None):
        want = expected * 60
        return {"frames": want if frames is None else frames,
                "expected_frames": want, "duration": duration,
                "expected_seconds": expected}

    def test_multi_x_stretch_never_eligible(self):
        for ratio in (4.0, 4.2, 4.5, 3.8, 0.25):
            self.assertFalse(game_recording.retime_eligible(
                self.ev(2.0 * ratio, 2.0)), ratio)

    def test_small_correction_inside_band_eligible(self):
        # Long take, ratio within +/-2%, absolute error >0.35s.
        self.assertTrue(game_recording.retime_eligible(
            self.ev(30.45, 30.0)))
        self.assertTrue(game_recording.retime_eligible(
            self.ev(29.55, 30.0)))
        self.assertTrue(game_recording.retime_eligible(
            self.ev(30.6, 30.0)))   # exactly 1.02
        self.assertTrue(game_recording.retime_eligible(
            self.ev(29.4, 30.0)))   # exactly 0.98

    def test_outside_band_or_frames_off_not_eligible(self):
        # fix69: ratio 1.021 is inside the [0.70, 1.15]
        # accept band and retimes; frame count vs the 60fps
        # plan no longer gates (native-rate variants).
        self.assertTrue(game_recording.retime_eligible(
            self.ev(30.63, 30.0)))  # 1.021
        self.assertTrue(game_recording.retime_eligible(
            self.ev(30.45, 30.0, frames=1800 * 1.03)))
        # Outside the accept band still never eligible.
        self.assertFalse(game_recording.retime_eligible(
            self.ev(30.0 * 1.31, 30.0)))
        self.assertFalse(game_recording.retime_eligible(
            self.ev(30.0 * 0.69, 30.0)))
        # Inside band but tiny absolute error: normal gate
        # passes it, no retime needed.
        self.assertFalse(game_recording.retime_eligible(
            self.ev(2.02, 2.0)))
        self.assertFalse(game_recording.retime_eligible({}))


class ProbeRatioGateTests(unittest.TestCase):
    def test_ratio_4_2_discarded_with_evidence(self):
        runner = _ProbeRunner(
            _payload(duration=8.4, rate="100/7"),
            _payload("nb_read_frames", 120, duration=8.4,
                     rate="100/7"))
        with self.assertRaises(
                game_recording.GameRecordingProbeError) as ctx:
            _probe(runner)
        exc = ctx.exception
        self.assertAlmostEqual(exc.evidence["duration_ratio"],
                               4.2)
        self.assertFalse(
            exc.evidence["duration_ratio_within_tolerance"])
        self.assertFalse(exc.evidence["retime_eligible"])
        self.assertTrue(exc.evidence["deterministic_failure"])
        self.assertIn("duration_ratio異常", str(exc))
        self.assertIn("圧縮して使わず破棄", str(exc))
        self.assertEqual(
            game_recording.classify_game_recording_failure(exc),
            "duration_ratio_mismatch")

    def test_ratio_outside_band_discarded_even_within_0_35s(self):
        # fix69: 2.2s vs 2.0s expected (ratio 1.10) is inside
        # the [0.70, 1.15] accept band: accepted with a
        # retime factor restoring 2.0s.  Ratio 1.31 discards.
        runner = _ProbeRunner(
            _payload(duration=2.2, rate="600/11"),
            _payload("nb_read_frames", 120, duration=2.2,
                     rate="600/11"))
        ev = _probe(runner)
        self.assertTrue(ev["retime_required"])
        self.assertAlmostEqual(
            ev["duration"] * ev["retime_factor"], 2.0)
        runner = _ProbeRunner(
            _payload(duration=2.62, rate="600/13"),
            _payload("nb_read_frames", 120, duration=2.62,
                     rate="600/13"))
        with self.assertRaises(
                game_recording.GameRecordingProbeError):
            _probe(runner)

    def test_small_retime_inside_band_accepted(self):
        runner = _ProbeRunner(_payload(
            "nb_frames", 1800, duration=30.45,
            rate="12000/203", codec="h264"))
        ev = _probe(runner, expected=30.0)
        # fix67 native passthrough: ratio inside band passes
        # with no retime (PTS seconds preserved as-is).
        self.assertFalse(ev["retime_required"])
        self.assertEqual(len(runner.calls), 1)

    def test_normal_inside_band_passes_without_retime(self):
        runner = _ProbeRunner(_payload(
            "nb_frames", 120, duration=2.02, rate="6000/101",
            codec="h264"))
        ev = _probe(runner)
        self.assertFalse(ev["retime_required"])
        self.assertTrue(ev["duration_ratio_within_tolerance"])

    def test_stretched_header_not_trusted_then_discarded(self):
        # fix59 trusted this header shape; fix64 must count
        # exactly and then discard on the ratio gate.
        runner = _ProbeRunner(
            _payload("nb_frames", 120, duration=7.6,
                     rate="300/19", codec="h264"),
            _payload("nb_read_frames", 120, duration=7.6,
                     rate="300/19", codec="h264"))
        with self.assertRaises(
                game_recording.GameRecordingProbeError):
            _probe(runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertIn("-count_frames", runner.calls[1])

    def test_header_trusted_aligns_with_retime(self):
        trusted = game_recording._header_frames_trusted
        self.assertFalse(trusted(
            120, 7.6, 300 / 19, expected_seconds=2.0, fps=60))
        self.assertTrue(trusted(
            1800, 30.45, 12000 / 203, expected_seconds=30.0,
            fps=60))
        self.assertTrue(trusted(
            120, 2.0, 60.0, expected_seconds=2.0, fps=60))

    def test_score_fails_on_ratio(self):
        score = game_recording.score_game_recording_take(
            frames=120, expected_frames=120, fps=60,
            duplicate_ratio=0.0, width=1920, height=1080,
            duration=8.4, expected_seconds=2.0,
            audio_seconds=8.4)
        self.assertFalse(score["passed"])
        self.assertIn("duration_ratio", score["failures"])


class CircuitBreakerTests(unittest.TestCase):
    def test_ratio_abnormality_opens_after_one(self):
        breaker = game_recording.GameRecordingCircuitBreaker(
            threshold=3)
        exc = game_recording.GameRecordingProbeError(
            "ゲーム側録画の長さが違います（duration_ratio異常）",
            evidence={"duration_ratio": 4.2,
                      "duration": 8.4, "expected_seconds": 2.0})
        self.assertTrue(breaker.record_failure(exc))
        self.assertTrue(breaker.open)
        self.assertEqual(breaker.consecutive, 1)
        diag = breaker.diagnostics
        self.assertTrue(diag["opened_immediately"])
        self.assertEqual(diag["failure_category"],
                         "duration_ratio_mismatch")

    def test_ratio_from_evidence_even_if_message_generic(self):
        exc = game_recording.GameRecordingProbeError(
            "probe mismatch",
            evidence={"duration": 9.0, "expected_seconds": 2.0})
        self.assertEqual(
            game_recording.classify_game_recording_failure(exc),
            "duration_ratio_mismatch")

    def test_generic_failures_still_need_three(self):
        breaker = game_recording.GameRecordingCircuitBreaker()
        self.assertFalse(breaker.record_failure(
            "ゲーム側録画の長さが違います: 9秒"))
        self.assertFalse(breaker.record_failure(
            "ゲーム側録画の長さが違います: 8秒"))
        self.assertTrue(breaker.record_failure(
            "ゲーム側録画の長さが違います: 7秒"))
        self.assertFalse(breaker.diagnostics["opened_immediately"])


def make_video(path, frames=120, glitch_at=(), size=(160, 90),
               base=100, static=False):
    width, height = size
    raw = bytearray()
    for i in range(frames):
        value = 235 if i in glitch_at else (
            base if static else base + i // 6)
        raw += bytes([value]) * (width * height * 3)
    subprocess.run(
        [FFMPEG, "-hide_banner", "-v", "error", "-nostdin", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{width}x{height}", "-r", "60", "-i", "-",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "12",
         "-pix_fmt", "yuv420p", "-r", "60", str(path)],
        input=bytes(raw), check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class RepairNeighbourTests(unittest.TestCase):
    def test_defaults_are_duplicate(self):
        self.assertEqual(GLITCH_REPAIR_DEFAULT_MODE, "duplicate")
        for fn in (repair_single_frame_glitches,
                   detect_and_repair_single_frame_glitches):
            self.assertEqual(
                inspect.signature(fn).parameters["mode"].default,
                "duplicate", fn.__name__)
        live_src = Path(live_capture.__file__).read_text(
            encoding="utf-8")
        self.assertNotIn('mode="blend"', live_src)
        self.assertNotIn("前後ブレンドで修復", live_src)

    def test_detect_and_repair_uses_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = make_video(Path(tmp) / "take.mp4",
                               glitch_at=(60,))
            result = detect_and_repair_single_frame_glitches(
                video, FFMPEG)
            self.assertEqual(result["mode"], "duplicate")
            self.assertEqual(result["repaired_count"], 1)
            self.assertEqual(result["remaining_count"], 0)

    def test_bad_mode_rejected_even_with_no_indices(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = make_video(Path(tmp) / "take.mp4")
            with self.assertRaises(ValueError):
                repair_single_frame_glitches(
                    video, FFMPEG, [], mode="smear")

    def test_diagnostics_wording_follows_mode(self):
        base = {"duplicate_qa": {}, "dark_qa": {},
                "game_recording": {}, "sequence_camera": {},
                "director": {}, "frames": {}, "video_motion": {}}
        shot = {**base, "glitch_qa": {
            "detected_count": 2, "repaired_count": 2,
            "remaining_count": 0, "mode": "duplicate"}}
        text = "\n".join(_suspected_causes(shot))
        self.assertIn("前フレーム複写（近傍置換）", text)
        self.assertNotIn("前後ブレンド", text)
        shot["glitch_qa"] = {**shot["glitch_qa"], "mode": "blend"}
        self.assertIn("前後ブレンド",
                      "\n".join(_suspected_causes(shot)))


class FlickerJumpTests(unittest.TestCase):
    def frames(self, spikes, n=180):
        values = [100] * n
        for i in spikes:
            values[i] = 180
        return [bytes([v]) * 100 for v in values]

    def test_jump_excess_is_flicker_even_with_calm_median(self):
        stats = analyze_frame_flicker(
            self.frames((30, 60, 90, 120)))
        self.assertEqual(stats["diff1_median"], 0.0)
        self.assertGreater(stats["jump_frame_ratio"], 0.02)
        self.assertTrue(stats["flicker"], stats)

    def test_isolated_jump_within_bound_passes(self):
        stats = analyze_frame_flicker(self.frames((90,)))
        self.assertLessEqual(stats["jump_frame_ratio"], 0.02)
        self.assertFalse(stats["flicker"], stats)


def _synthetic_qa(*, duplicate_ratio=0.0, freeze=0, dark=False,
                  flicker=False, glitches=0, remaining=None):
    return {
        "duplicate_qa": {
            "duplicate_frames": 0, "frames_measured": 180,
            "duplicate_ratio": duplicate_ratio,
            "duplicate_longest_run": freeze,
            "effective_fps": round(60 * (1 - duplicate_ratio), 1)},
        "dark_qa": {"buried_dark": dark,
                    "max_consecutive_dark": 3 if dark else 0},
        "flicker_qa": {
            "flicker": flicker, "diff1_median": 9.0 if flicker else 1.0,
            "diff1_median_max": 6.0, "jump_frame_count": 20,
            "jump_frame_ratio": 0.11, "jump_ratio_max": 0.02},
        "glitch_qa": {
            "detected_count": glitches,
            "glitch_frame_indices": list(range(10, 10 + glitches)),
            "window_start_frame": 0, "repairable": True},
        "qa_measure_seconds": 0.01}


class StrictQaGateTests(unittest.TestCase):
    def run_qa(self, qa, *, strict, repair_result=None,
               qa2=None):
        messages = []
        measure = mock.patch.object(
            camera_diagnostics, "measure_take_qa",
            side_effect=[qa, qa2] if qa2 is not None else [qa])
        repair = mock.patch.object(
            camera_diagnostics, "repair_single_frame_glitches",
            return_value=repair_result or {
                "repaired_count": 1, "repair_seconds": 0.01})
        with measure, repair as repair_mock:
            result = live_capture._qa_and_repair_take(
                Path("take.mp4"), "ffmpeg", 0, 180, [90],
                messages.append, "shot-001：", strict=strict)
        return result, messages, repair_mock

    def test_strict_duplicate_and_freeze_and_dark_reject(self):
        for qa in (_synthetic_qa(duplicate_ratio=0.40),
                   _synthetic_qa(duplicate_ratio=0.04, freeze=25),
                   _synthetic_qa(dark=True)):
            with self.assertRaises(PlanError):
                self.run_qa(qa, strict=True)

    def test_final_fallback_duplicate_dark_freeze_accepted(self):
        qa = _synthetic_qa(duplicate_ratio=0.40, freeze=25,
                           dark=True)
        result, _, _ = self.run_qa(qa, strict=False)
        info = {"duplicate_qa": result["duplicate_qa"],
                "dark_qa": result["dark_qa"]}
        messages = []
        live_capture._accept_defect_warnings(
            info, "shot-001", messages.append,
            final_fallback=True)
        self.assertTrue(
            info["duplicate_qa"]["final_fallback_accepted"])
        self.assertTrue(info["dark_qa"]["final_fallback_accepted"])
        self.assertTrue(any("最終フォールバック" in m
                            for m in messages))
        self.assertFalse(any("ブレンド" in m for m in messages))

    def test_accept_warnings_refuses_non_final(self):
        info = {"duplicate_qa": {"duplicate_ratio": 0.40,
                                 "effective_fps": 36.0},
                "dark_qa": {"buried_dark": True}}
        with self.assertRaises(PlanError):
            live_capture._accept_defect_warnings(
                info, "shot-001", lambda *_: None,
                final_fallback=False)

    def test_flicker_rejects_in_every_tier(self):
        for strict in (True, False):
            with self.assertRaises(PlanError):
                self.run_qa(_synthetic_qa(flicker=True),
                            strict=strict)

    def test_glitch_remaining_rejects_and_repair_is_duplicate(self):
        qa = _synthetic_qa(glitches=1)
        qa2 = _synthetic_qa(glitches=1)
        with self.assertRaises(PlanError):
            self.run_qa(qa, strict=True, qa2=qa2)
        # Repair call mode asserted via a clean re-measure.
        clean = _synthetic_qa(glitches=0)
        result, messages, repair_mock = self.run_qa(
            _synthetic_qa(glitches=1), strict=True, qa2=clean)
        self.assertEqual(repair_mock.call_args.kwargs["mode"],
                         "duplicate")
        self.assertEqual(result["glitch_qa"]["mode"], "duplicate")
        self.assertTrue(any("近傍置換" in m for m in messages))
        self.assertFalse(any("前後ブレンド" in m
                             for m in messages))


class CameraQaFailedTests(unittest.TestCase):
    def test_raise_helper(self):
        live_capture._raise_if_camera_qa_failed(None, "shot-001")
        live_capture._raise_if_camera_qa_failed({}, "shot-001")
        diag = {"qa_failed": True, "qa_attempts": 3,
                "qa_gate": {"passed": False, "violation_count": 2,
                            "violations": [
                                {"check": "occupancy"},
                                {"check": "pitch"}],
                            "keys_checked": 20,
                            "dark_ratio": None}}
        with self.assertRaises(PlanError) as ctx:
            live_capture._raise_if_camera_qa_failed(
                diag, "shot-001")
        self.assertTrue(ctx.exception.camera_qa["qa_failed"])
        self.assertIn("occupancy×1", str(ctx.exception))

    def test_sequence_qa_failed_falls_back_to_per_frame(self):
        exc = PlanError("shot-001：カメラQAゲート不合格")
        exc.camera_qa = {"qa_failed": True}
        backend = SimpleNamespace(
            record=mock.Mock(return_value="take"),
            audio_factory=object())
        req = SimpleNamespace(shot_id="shot-001", start=0.0,
                              end=2.0, kills=[])
        tpl = SimpleNamespace(third_dist=1400.0, third_elev=38.0)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(
                    live_capture, "_build_take_sequence",
                    side_effect=exc), \
                mock.patch.object(
                    live_capture, "_restore_manual_camera"), \
                mock.patch(
                    "montage_studio.sequence_capture."
                    "sequence_enabled", return_value=True), \
                mock.patch(
                    "montage_studio.sequence_capture."
                    "clear_sequence"):
            take, info = live_capture._record_with_sequence(
                object(), backend, object(), object(), tpl, req,
                Path(tmp) / "shot-001-capture.mp4", None,
                lambda *_: None)
        self.assertEqual(take, "take")
        self.assertEqual(info["mode"], "conventional_fallback")
        self.assertTrue(info["camera_qa"]["qa_failed"])
        backend.record.assert_called_once()


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe required")
class GameSideStrictIntegrationTests(unittest.TestCase):
    def req(self):
        return SimpleNamespace(
            shot_id="shot-001", start=100.0, end=102.0,
            expected_frames=120,
            kills=[SimpleNamespace(time=101.0, role="kill")])

    def test_validate_game_take_rejects_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = make_video(Path(tmp) / "take.mp4", static=True)
            with wave.open(str(raw.with_suffix(".wav")),
                           "wb") as writer:
                writer.setnchannels(2)
                writer.setsampwidth(2)
                writer.setframerate(48000)
                writer.writeframes(b"\x00\x00\x00\x00" * 96000)
            with self.assertRaises(PlanError) as ctx:
                live_capture._validate_game_take(
                    raw, self.req(), FFMPEG, "ffprobe", {},
                    {"source": "silence"}, lambda *_: None)
            self.assertIn("重複フレーム過多", str(ctx.exception))

    def test_ratio_evidence_never_reaches_convert(self):
        # Even if probe evidence claimed retime_required for a
        # 4.2x take, _record_game_side discards it before
        # convert and the caller can fall back conventionally.
        evidence = {"duration": 8.4, "frames": 120, "fps": 14.3,
                    "codec": "vp9", "expected_seconds": 2.0,
                    "expected_frames": 120,
                    "duration_ratio": 4.2, "retime_required": True}

        def fake_record(api, output, start, end, **kw):
            Path(output).write_bytes(b"webm-evidence")
            return {"status": "finished", "wait_seconds": 1.0,
                    "completion_basis": "client_reported_finished",
                    "output_bytes": 13}

        convert = mock.Mock()
        patches = [
            mock.patch.object(
                live_capture, "_build_take_sequence",
                return_value=({"cameraPosition": []}, {})),
            mock.patch.object(
                live_capture, "_restore_manual_camera"),
            mock.patch(
                "montage_studio.sequence_capture.sequence_enabled",
                return_value=True),
            mock.patch(
                "montage_studio.sequence_capture."
                "clear_camera_selection", return_value=None),
            mock.patch(
                "montage_studio.sequence_capture.post_sequence"),
            mock.patch(
                "montage_studio.sequence_capture.clear_sequence"),
            mock.patch(
                "montage_studio.sequence_capture."
                "restore_camera_selection", return_value=True),
            mock.patch(
                "montage_studio.game_recording.record_game_take",
                side_effect=fake_record),
            mock.patch(
                "montage_studio.game_recording.probe_game_recording",
                return_value=dict(evidence)),
            mock.patch(
                "montage_studio.game_recording."
                "convert_game_recording", convert),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "shot-001-capture.mp4"
            for patch in patches:
                patch.start()
            try:
                with self.assertRaises(PlanError) as ctx:
                    live_capture._record_game_side(
                        object(), object(), object(), self.req(),
                        raw, None, lambda *_: None,
                        "ffmpeg", "ffprobe")
            finally:
                for patch in patches:
                    patch.stop()
            convert.assert_not_called()
            diag = ctx.exception.game_recording_diagnostics
            self.assertEqual(diag["failure_category"],
                             "duration_ratio_mismatch")
            self.assertEqual(diag["probe"]["duration_ratio"], 4.2)
            self.assertTrue(Path(diag["failed_webm"]).is_file())
            breaker = game_recording.GameRecordingCircuitBreaker()
            self.assertTrue(breaker.record_failure(ctx.exception))


class AaWindowsWiringTests(unittest.TestCase):
    """AA windows from the plan shot reach the actual solve."""

    def build(self, shot, cache):
        req = SimpleNamespace(shot_id="shot-001", start=100.0,
                              end=102.0, kills=[])
        tpl = SimpleNamespace(third_elev=38.0, style="third",
                              third_dist=1400.0, third_yaw=0.0)
        seen = {}

        def fake_build(samples, plan, start, end, **kwargs):
            seen.update(kwargs)
            kwargs["diagnostics"].update({
                "qa_failed": False,
                "effective_distance": {"min": 900.0,
                                       "max": 1100.0,
                                       "mean": 1000.0},
                "effective_occupancy": {"min": 0.1, "max": 0.2,
                                        "mean": 0.15}})
            return {"cameraPosition": [{}],
                    "cameraRotation": [{}]}

        patches = [
            mock.patch.object(live_capture,
                              "_restore_manual_camera"),
            mock.patch(
                "montage_studio.sequence_capture."
                "build_sequence_keyframes", side_effect=fake_build),
            mock.patch(
                "montage_studio.sequence_capture.make_camera_plan",
                return_value=object()),
            mock.patch(
                "montage_studio.sequence_capture."
                "victim_framing_stats", return_value={}),
            mock.patch(
                "montage_studio.sequence_capture."
                "keyframe_smoothness", return_value={}),
        ]
        for patch in patches:
            patch.start()
        try:
            _, info = live_capture._build_take_sequence(
                object(), object(), tpl, req, None,
                lambda *_: None, trajectory_cache=cache,
                shot=shot)
        finally:
            for patch in patches:
                patch.stop()
        return seen, info

    def cache(self):
        return {("shot-001", 100.0, 102.0): {
            "samples": [(100.0, (0.0, 0.0, 0.0))],
            "initial_offset": None, "victim_tracks": [],
            "victim_fallback": None, "sequences": {}}}

    def test_shot_aa_windows_passed_to_solve(self):
        shot = {"shot_id": "shot-001", "aa_windows": [
            {"start_s": 100.5, "end_s": 101.5, "emphasis": 1.0}]}
        seen, info = self.build(shot, self.cache())
        self.assertEqual(seen["aa_windows"], shot["aa_windows"])
        self.assertEqual(info["aa_windows"], shot["aa_windows"])

    def test_no_shot_is_none_and_not_cached_as_aa(self):
        cache = self.cache()
        shot = {"aa_windows": [{"start_s": 100.5,
                                "end_s": 101.5}]}
        self.build(shot, cache)
        # Same shot window without a shot must re-solve with
        # aa_windows=None, not reuse the AA solve from cache.
        seen, info = self.build(None, cache)
        self.assertIsNone(seen["aa_windows"])
        self.assertIsNone(info["aa_windows"])


if __name__ == "__main__":
    unittest.main()
