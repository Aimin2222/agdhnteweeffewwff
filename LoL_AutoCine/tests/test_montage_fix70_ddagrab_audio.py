"""fix70: ddagrab-centred external capture + game audio.

Aimin/Qwen 2026-12-15: OBS-free external capture is the
main filming path -- ddagrab (DXGI) + NVENC, sequence bulk,
FrameCap=60.  Stock ffmpeg has no wasapi loopback source,
so game audio is recorded separately (PyAudioWPatch WASAPI
loopback -> dshow loopback -> none, reason recorded).
10:04 PC external take: 269 frames / 50.7 effective fps /
5.30s for a 4.02s window (ratio 1.32) was discarded for
31-33% duplicate conventional filming; over-long external
takes are now trim-accepted, and duplicate QA is judged by
effective fps (>=40 accepted) instead of the 5% ratio.
"""
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from montage_studio import game_recording as gr


def _probe_runner(frames, duration, rate="60/1"):
    def run(argv, **kw):
        stream = {"codec_name": "h264", "width": 1920,
                  "height": 1080, "avg_frame_rate": rate,
                  "r_frame_rate": rate, "time_base": "1/1000",
                  "nb_frames": str(frames),
                  "nb_read_frames": str(frames)}
        payload = {"streams": [stream],
                   "format": {"duration": str(duration)}}
        return mock.Mock(returncode=0,
                         stdout=json.dumps(payload), stderr="")
    return run


class DdagrabArgsTest(unittest.TestCase):
    def test_main_variant_is_ddagrab_with_game_audio(self):
        main = gr.RECORDING_VARIANTS[0]
        self.assertTrue(main["external_capture"])
        self.assertEqual(main["capture_backend"], "ddagrab")
        self.assertTrue(main["game_audio"])
        exp = gr.variant_experiment(main)
        self.assertEqual(exp["capture_backend"], "ddagrab")
        self.assertTrue(exp["game_audio"])
        self.assertEqual(
            gr.RECORDING_METHOD,
            "leaguedirector_official_v7_ddagrab_main")

    def test_ddagrab_args(self):
        args = gr.external_capture_args(
            "ffmpeg", "out.mp4", 5.32, backend="ddagrab",
            encode_args=["-c:v", "h264_nvenc", "-cq", "16"])
        joined = " ".join(args)
        self.assertIn("-f lavfi", joined)
        self.assertIn("ddagrab=output_idx=0:framerate=60",
                      joined)
        self.assertIn("hwdownload", joined)
        self.assertIn("h264_nvenc", joined)
        self.assertNotIn("wasapi", joined)
        self.assertNotIn("gdigrab", joined)

    def test_gdigrab_args_unchanged_default(self):
        args = gr.external_capture_args("ffmpeg", "o.mp4", 4.0)
        self.assertIn("-f gdigrab", " ".join(args))


class TrimAcceptTest(unittest.TestCase):
    # 10:04 PC measured external take.
    FRAMES, DURATION, EXPECTED = 269, 5.30, 4.02

    def test_trim_acceptable_measured_shape(self):
        self.assertTrue(gr.trim_acceptable(
            self.DURATION / self.EXPECTED,
            self.FRAMES, self.EXPECTED))

    def test_trim_rejects_multi_x_and_sparse(self):
        self.assertFalse(gr.trim_acceptable(4.2, 1000, 4.02))
        self.assertFalse(gr.trim_acceptable(1.32, 60, 4.02))
        self.assertFalse(gr.trim_acceptable(1.10, 269, 4.02))
        self.assertFalse(gr.trim_acceptable(None, 269, 4.02))

    def test_probe_trim_accepts_external_only(self):
        ev = gr.probe_game_recording(
            "cap.mp4", "ffprobe",
            expected_seconds=self.EXPECTED,
            runner=_probe_runner(self.FRAMES, self.DURATION),
            trim_accept=True)
        self.assertTrue(ev["trim_accepted"])
        self.assertFalse(ev["retime_required"])
        self.assertEqual(ev["retime_factor"], 1.0)
        verdict = gr.probe_verdict(ev)
        self.assertTrue(verdict["passed"])
        self.assertTrue(verdict["preferred"])  # 50.7fps
        self.assertTrue(verdict["trim_accepted"])
        # Same shape game-side (no trim_accept) still fails.
        with self.assertRaises(gr.GameRecordingProbeError):
            gr.probe_game_recording(
                "cap.mp4", "ffprobe",
                expected_seconds=self.EXPECTED,
                runner=_probe_runner(self.FRAMES,
                                     self.DURATION))


class GameAudioDeviceTest(unittest.TestCase):
    LISTING = (
        '[dshow @ 0] DirectShow video devices\n'
        '[dshow @ 0]  "Integrated Camera"\n'
        '[dshow @ 0] DirectShow audio devices\n'
        '[dshow @ 0]  "マイク (Realtek Audio)"\n'
        '[dshow @ 0]  "ステレオ ミキサー (Realtek Audio)"\n'
        '[dshow @ 0]     Alternative name "@device_cm_..." \n')

    def test_parse_and_choose_loopback_not_mic(self):
        devices = gr.parse_dshow_audio_devices(self.LISTING)
        self.assertEqual(len(devices), 2)
        self.assertEqual(
            gr.choose_game_audio_device(devices),
            "ステレオ ミキサー (Realtek Audio)")

    def test_no_loopback_no_guess_and_override(self):
        self.assertIsNone(gr.choose_game_audio_device(
            ["マイク (Realtek Audio)"]))
        self.assertEqual(
            gr.choose_game_audio_device([], "My Device"),
            "My Device")

    def test_disabled_by_env(self):
        handle = gr.start_game_audio_capture(
            "ffmpeg", "a.wav",
            env={"MONTAGE_GAME_AUDIO": "0"})
        self.assertEqual(handle["source"], "none")

    def test_wasapi_loopback_fake_module(self):
        class FakeStream:
            def __init__(self):
                self.reads = 0

            def read(self, n, exception_on_overflow=False):
                self.reads += 1
                return b"\x01\x00\x02\x00" * 256

            def stop_stream(self):
                pass

            def close(self):
                pass

        class FakePyAudio:
            def get_default_wasapi_loopback(self):
                return {"index": 7, "name": "Speakers [Loopback]",
                        "maxInputChannels": 2,
                        "defaultSampleRate": 48000}

            def open(self, **kw):
                assert kw["input_device_index"] == 7
                return FakeStream()

            def terminate(self):
                pass

        class FakeModule:
            paInt16 = 8
            paWASAPI = 13
            PyAudio = FakePyAudio

        with tempfile.TemporaryDirectory() as td:
            dst = str(Path(td) / "game.wav")
            handle = gr.start_game_audio_capture(
                "ffmpeg", dst, env={},
                audio_module=FakeModule)
            self.assertEqual(
                handle["source"],
                "wasapi_loopback_pyaudiowpatch")
            import time
            time.sleep(0.05)
            written = handle["_stop"]()
            self.assertGreater(written, 0)
            with wave.open(dst, "rb") as reader:
                self.assertEqual(reader.getnchannels(), 2)
                self.assertEqual(reader.getframerate(), 48000)
                self.assertGreater(reader.getnframes(), 0)

    def test_extract_audio_segment_args(self):
        seen = {}

        def runner(argv, **kw):
            seen["argv"] = argv
            return mock.Mock(returncode=0, stdout="",
                             stderr="")

        gr.extract_audio_segment(
            "ffmpeg", "in.wav", "out.wav", 1.05, 2.52,
            tempo=1.0, runner=runner)
        joined = " ".join(seen["argv"])
        self.assertIn("-ss 1.050000", joined)
        self.assertIn("-t 2.520000", joined)
        self.assertNotIn("atempo", joined)


class RecordExternalCaptureTest(unittest.TestCase):
    def _run(self, td, fail_first=False):
        calls = []

        class Api:
            def seek(self, t):
                calls.append(("seek", t))

            def set_playback(self, **kw):
                calls.append(("play", kw))

        class Proc:
            def __init__(self, dead=False):
                self.dead = dead
                self.stderr = mock.Mock(
                    read=lambda: b"ddagrab: no such filter",
                    close=lambda: None)

            def poll(self):
                return 1 if self.dead else None

            def communicate(self, input=None, timeout=None):
                return (b"", b"")

            def kill(self):
                pass

        state = {"n": 0}

        def fake_popen(args, **kw):
            calls.append(("popen", args))
            state["n"] += 1
            if fail_first and state["n"] == 1:
                return Proc(dead=True)
            Path(args[-1]).write_bytes(b"x" * 100)
            return Proc()

        def fake_audio(ffmpeg, dst, env=None):
            Path(dst).write_bytes(b"RIFF" + b"\x00" * 100)
            return {"source": "wasapi_loopback_pyaudiowpatch",
                    "path": dst, "device": "Speakers",
                    "reason": "", "_stop": lambda: 104}

        cfg = Path(td) / "game.cfg"
        original = "[General]\nFrameCap=144\n"
        cfg.write_text(original)
        # Fake clock: each call advances 1s so the capture
        # deadline passes without real waiting.
        ticks = iter(range(1000))
        diag = gr.record_external_capture(
            Api(), "ffmpeg", str(Path(td) / "cap.mp4"),
            10.0, 12.52,
            env={"MONTAGE_GAME_CFG": str(cfg)},
            popen=fake_popen, sleep=lambda _s: None,
            clock=lambda: float(next(ticks)),
            audio_starter=fake_audio)
        self.assertEqual(cfg.read_text(), original)
        return diag, calls

    def test_ddagrab_with_game_audio(self):
        with tempfile.TemporaryDirectory() as td:
            diag, calls = self._run(td)
            self.assertEqual(diag["capture_backend"],
                             "ddagrab")
            self.assertEqual(
                diag["game_audio"]["source"],
                "wasapi_loopback_pyaudiowpatch")
            self.assertEqual(diag["game_audio"]["bytes"], 104)
            self.assertIn("play_offset_seconds", diag)

    def test_ddagrab_failure_falls_back_gdigrab(self):
        with tempfile.TemporaryDirectory() as td:
            diag, calls = self._run(td, fail_first=True)
            self.assertEqual(diag["capture_backend"],
                             "gdigrab")
            self.assertIn("capture_fallback", diag)
            popens = [c for c in calls if c[0] == "popen"]
            self.assertEqual(len(popens), 2)
            self.assertIn("ddagrab", " ".join(popens[0][1]))
            self.assertIn("gdigrab", " ".join(popens[1][1]))


class DuplicateGateEffectiveFpsTest(unittest.TestCase):
    """Strict QA accepts >=40 effective fps duplicates."""

    def _qa(self, dup, eff):
        from montage_studio import live_capture as lc
        qa = {"duplicate_qa": {"duplicate_ratio": dup,
                               "effective_fps": eff,
                               "duplicate_longest_run": 3},
              "dark_qa": {"buried_dark": False},
              "glitch_qa": {"detected_count": 0,
                            "window_start_frame": 0},
              "flicker_qa": {"flicker": False}}
        with mock.patch(
                "montage_studio.camera_diagnostics."
                "measure_take_qa", return_value=dict(qa)):
            return lc._qa_and_repair_take(
                Path("raw.mp4"), "ffmpeg", 0, 100, [],
                lambda _s: None, "ゲーム側録画",
                reject_dark=True, strict=True)

    def test_46fps_23pct_duplicates_accepted(self):
        result = self._qa(0.23, 46.2)
        self.assertIn("strict_gate", result)

    def test_35fps_duplicates_rejected(self):
        from montage_studio.planner import PlanError
        with self.assertRaises(PlanError):
            self._qa(0.42, 34.8)


if __name__ == "__main__":
    unittest.main()
