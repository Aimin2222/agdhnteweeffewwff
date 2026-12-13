"""fix51: game-side recording (lolnam方式) is primary filming."""
import os
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from montage_studio import game_recording, live_capture


class FakeApi:
    def __init__(self, states=(), fail_post=False):
        self.states = list(states)
        self.posts = []
        self.fail_post = fail_post
        self.current = {"recording": False}

    def get(self, path):
        assert path == "/replay/recording"
        if self.states:
            self.current = self.states.pop(0)
        return dict(self.current)

    def post(self, path, body):
        self.posts.append((path, dict(body)))
        if self.fail_post and body.get("recording"):
            raise RuntimeError("client refused")
        if path == "/replay/recording":
            self.current = {"recording": bool(body.get("recording"))}
        return {}


class EnabledTests(unittest.TestCase):
    def test_default_on_explicit_off_only(self):
        self.assertTrue(game_recording.game_recording_enabled({}))
        self.assertTrue(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": "1"}))
        self.assertTrue(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": "maybe"}))
        for value in ("0", " false ", "OFF", "no"):
            self.assertFalse(game_recording.game_recording_enabled(
                {"MONTAGE_GAME_RECORDING": value}))


class WaitFinishedTests(unittest.TestCase):
    def test_client_reported_finished(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "take.webm"
            out.write_bytes(b"x" * 100)
            api = FakeApi([{"recording": True},
                           {"recording": True},
                           {"recording": False}])
            session = game_recording.GameRecordingSession(api, env={})
            diag = session.wait_finished(
                out, timeout=10, poll_seconds=0,
                sleep=lambda _s: None)
            self.assertEqual(diag["completion_basis"],
                             "client_reported_finished")
            self.assertEqual(diag["output_bytes"], 100)

    def test_timeout_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "missing.webm"
            api = FakeApi([{"recording": True}] * 50)
            ticks = iter([0, 0.1, 0.2, 99])
            session = game_recording.GameRecordingSession(api, env={})
            with self.assertRaises(
                    game_recording.GameRecordingError):
                session.wait_finished(
                    out, timeout=1, poll_seconds=0,
                    sleep=lambda _s: None,
                    clock=lambda: next(ticks))
            self.assertEqual(session.diagnostics["status"], "timeout")


class RecordGameTakeTests(unittest.TestCase):
    def test_start_failure_raises_and_restores(self):
        api = FakeApi(fail_post=True)
        with self.assertRaises(game_recording.GameRecordingError):
            game_recording.record_game_take(
                api, "take.webm", 10.0, 14.0)
        # previous state was read; nothing left recording
        self.assertFalse(api.current["recording"])

    def test_disabled_raises(self):
        api = FakeApi()
        with self.assertRaises(game_recording.GameRecordingError):
            game_recording.record_game_take(
                api, "take.webm", 10.0, 14.0,
                env={"MONTAGE_GAME_RECORDING": "0"})
        self.assertEqual(api.posts, [])


class ConvertTests(unittest.TestCase):
    def test_convert_failure_raises(self):
        def runner(args, **kw):
            return SimpleNamespace(returncode=1, stderr="boom")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(
                    game_recording.GameRecordingError):
                game_recording.convert_game_recording(
                    "ffmpeg", "a.webm", str(Path(tmp) / "b.mp4"),
                    runner=runner)


class WavFallbackTests(unittest.TestCase):
    def test_silence_when_no_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "take.wav"
            info = live_capture._write_game_take_wav(
                wav, 1.5, "ffmpeg", None, None, 10.0,
                lambda _s: None)
            self.assertEqual(info["source"], "silence")
            with wave.open(str(wav), "rb") as reader:
                self.assertAlmostEqual(
                    reader.getnframes() / reader.getframerate(),
                    1.5, places=2)


def _make_mp4(path, seconds=2.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i",
         f"testsrc2=size=1920x1080:rate=60:duration={seconds}",
         "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
         str(path)], check=True, capture_output=True, timeout=300)


class ValidateGameTakeTests(unittest.TestCase):
    def test_synthetic_take_passes_with_unverified_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "shot-001-capture.mp4"
            _make_mp4(raw, 2.0)
            live_capture._write_game_take_wav(
                raw.with_suffix(".wav"), 2.0, "ffmpeg", None, None,
                0.0, lambda _s: None)
            req = SimpleNamespace(
                shot_id="shot-001", start=100.0, end=102.0,
                expected_frames=120,
                kills=[SimpleNamespace(time=101.0, role="kill")])
            info = live_capture._validate_game_take(
                raw, req, "ffmpeg", "ffprobe",
                {"frames": 120}, {"source": "silence"},
                lambda _s: None)
            self.assertEqual(info["frames"], 120)
            self.assertEqual(info["event_offset_seconds"], [0.0])
            self.assertEqual(
                info["event_sync_basis"],
                "planned_frame_stepped_unverified")
            self.assertIn("duplicate_qa", info)


class RecordGameSideTests(unittest.TestCase):
    def test_success_path_records_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "shot-001-capture.mp4"
            req = SimpleNamespace(
                shot_id="shot-001", start=100.0, end=102.0,
                expected_frames=120,
                kills=[SimpleNamespace(time=101.0, role="kill")])
            posts = []

            def fake_record(api, output, start, end, **kw):
                Path(output).write_bytes(b"webm")
                return {"status": "finished",
                        "completion_basis": "client_reported_finished"}

            def fake_convert(ffmpeg, src, dst):
                _make_mp4(dst, 2.0)
                return str(dst)

            with mock.patch.object(
                    live_capture, "_build_take_sequence",
                    return_value=({"cameraPosition": []}, {})), \
                    mock.patch(
                        "montage_studio.sequence_capture.post_sequence",
                        side_effect=lambda api, seq: posts.append(seq)), \
                    mock.patch(
                        "montage_studio.sequence_capture.clear_sequence",
                        return_value=None), \
                    mock.patch(
                        "montage_studio.sequence_capture.sequence_enabled",
                        return_value=True), \
                    mock.patch(
                        "montage_studio.game_recording.record_game_take",
                        side_effect=fake_record), \
                    mock.patch(
                        "montage_studio.game_recording.probe_game_recording",
                        return_value={"frames": 120, "fps": 60.0}), \
                    mock.patch(
                        "montage_studio.game_recording.convert_game_recording",
                        side_effect=fake_convert), \
                    mock.patch.object(
                        live_capture, "_restore_manual_camera",
                        return_value=None):
                info = live_capture._record_game_side(
                    object(), object(), object(), req, raw, None,
                    lambda _s: None, "ffmpeg", "ffprobe")
            self.assertEqual(info["game_recording"]["status"], "used")
            self.assertEqual(
                info["sequence_camera"]["mode"], "game_recording")
            self.assertTrue(raw.is_file())
            self.assertTrue(raw.with_suffix(".wav").is_file())
            # webm intermediate cleaned up
            self.assertFalse(
                (Path(tmp) / "shot-001-capture-game.webm").exists())


if __name__ == "__main__":
    unittest.main()
