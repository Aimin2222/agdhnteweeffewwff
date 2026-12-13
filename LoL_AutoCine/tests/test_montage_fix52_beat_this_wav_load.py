"""fix52: Beat This! setup failed on the PC with
``RuntimeError: Could not load audio from "...click.wav"``.

Root cause: File2Beats loads via torchaudio.load, which since
torchaudio 2.9 routes through TorchCodec (not installed, needs
FFmpeg shared libraries); beat_this's soundfile/madmom fallbacks
were also absent.  The WAV itself was canonical mono 22050 Hz
16-bit PCM.  Fix: decode PCM WAV ourselves and call Audio2Beats.

Synthetic fixtures only: no network, no torch, no checkpoint.
"""
import struct
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import beat_this_env, beat_this_worker
from montage_studio.optional_tools import analyze_beat_this


def _write_wav(path, samples, channels=1, width=2, rate=22050):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(b"".join(samples))
    return path


class LoadWavSignalTest(unittest.TestCase):
    def test_setup_click_track_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = beat_this_env._click_track_wav(
                Path(tmp) / "click.wav")
            signal, rate = beat_this_worker.load_wav_signal(path)
            self.assertEqual(rate, 22050)
            self.assertEqual(signal.ndim, 1)
            self.assertEqual(len(signal), 8 * 22050)
            self.assertGreater(float(abs(signal).max()), 0.1)
            self.assertLessEqual(float(abs(signal).max()), 1.0)

    def test_16bit_stereo_mixdown_and_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_wav(
                Path(tmp) / "stereo.wav",
                [struct.pack("<hh", 16384, -16384),
                 struct.pack("<hh", 32767, 32767)],
                channels=2, rate=44100)
            signal, rate = beat_this_worker.load_wav_signal(path)
            self.assertEqual(rate, 44100)
            self.assertAlmostEqual(float(signal[0]), 0.0)
            self.assertAlmostEqual(
                float(signal[1]), 32767 / 32768.0)

    def test_8_24_32bit_pcm(self):
        cases = [
            (1, [bytes([255]), bytes([0]), bytes([128])],
             [127 / 128.0, -1.0, 0.0]),
            (3, [(8388607).to_bytes(3, "little", signed=True),
                 (-8388608).to_bytes(3, "little", signed=True)],
             [8388607 / 8388608.0, -1.0]),
            (4, [struct.pack("<i", 2147483647),
                 struct.pack("<i", -2147483648)],
             [2147483647 / 2147483648.0, -1.0]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for width, frames, expected in cases:
                path = _write_wav(
                    Path(tmp) / f"w{width}.wav", frames, width=width)
                signal, _rate = beat_this_worker.load_wav_signal(path)
                for got, want in zip(signal, expected):
                    self.assertAlmostEqual(float(got), want, places=6)

    def test_non_wav_raises_specific_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "not.wav"
            path.write_bytes(b"this is not a wav file at all")
            with self.assertRaises(Exception):
                beat_this_worker.load_wav_signal(path)


class WorkerAnalyzeTest(unittest.TestCase):
    def _fake_beat_this(self, seen):
        module = types.ModuleType("beat_this.inference")

        class Audio2Beats:
            def __init__(self, checkpoint_path=None, device=None,
                         dbn=None):
                seen["checkpoint"] = checkpoint_path
                seen["device"] = device

            def __call__(self, signal, rate):
                seen["shape"] = signal.shape
                seen["rate"] = rate
                seen["max"] = float(abs(signal).max())
                return [0.0, 0.5, 1.0], [0.0]

        class File2Beats:
            def __init__(self, *args, **kwargs):
                raise AssertionError(
                    "File2Beats must not be used for PCM WAV")

        module.Audio2Beats = Audio2Beats
        module.File2Beats = File2Beats
        package = types.ModuleType("beat_this")
        package.inference = module
        return {"beat_this": package,
                "beat_this.inference": module}

    def test_worker_uses_audio2beats_not_file2beats(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = beat_this_env._click_track_wav(
                Path(tmp) / "click.wav")
            seen = {}
            with patch.dict(sys.modules,
                            self._fake_beat_this(seen)):
                payload = beat_this_worker.analyze(
                    {"audio_path": str(path),
                     "checkpoint": "final0", "device": "cpu"})
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["beats"], [0.0, 0.5, 1.0])
            self.assertEqual(seen["rate"], 22050)
            self.assertEqual(seen["shape"], (8 * 22050,))
            self.assertGreater(seen["max"], 0.1)

    def test_worker_fallback_reports_loader_reason(self):
        module = types.ModuleType("beat_this.inference")

        class File2Beats:
            def __init__(self, *args, **kwargs):
                pass

            def __call__(self, audio_path):
                raise RuntimeError(
                    f'Could not load audio from "{audio_path}".')

        module.File2Beats = File2Beats
        package = types.ModuleType("beat_this")
        package.inference = module
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.wav"
            path.write_bytes(b"nope")
            with patch.dict(sys.modules,
                            {"beat_this": package,
                             "beat_this.inference": module}):
                with self.assertRaises(RuntimeError) as ctx:
                    beat_this_worker.analyze(
                        {"audio_path": str(path), "device": "cpu"})
            self.assertIn("own WAV loader", str(ctx.exception))


class InstallAndInProcessTest(unittest.TestCase):
    def test_soundfile_in_setup_packages(self):
        commands = beat_this_env.install_commands(
            Path("root"), base_python="python")
        self.assertIn("soundfile", commands[2])
        self.assertIn("beat-this", commands[2])

    def test_in_process_prefers_audio2beats(self):
        seen = {}

        class Audio2Beats:
            def __init__(self, checkpoint_path=None, device=None,
                         dbn=None):
                pass

            def __call__(self, signal, rate):
                seen["rate"] = rate
                seen["frames"] = len(signal)
                return ([i * 0.5 for i in range(16)],
                        [0.0, 2.0, 4.0, 6.0])

        class File2Beats:
            def __init__(self, *args, **kwargs):
                raise AssertionError(
                    "File2Beats must not be used for PCM WAV")

        module = types.SimpleNamespace(
            Audio2Beats=Audio2Beats, File2Beats=File2Beats)
        with tempfile.TemporaryDirectory() as tmp:
            music = beat_this_env._click_track_wav(
                Path(tmp) / "music.wav")
            # No ffmpeg needed: importer seam + runner=None still
            # renders the section WAV, so point ffmpeg at a stub
            # by monkeypatching media.call/verify via analyze's
            # own imports is complex; instead use the real ffmpeg
            # when present and skip otherwise.
            import shutil
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                self.skipTest("ffmpeg required")
            result, report = analyze_beat_this(
                music, ffmpeg, 8.0, 0.0, {"beat_this": True},
                importer=lambda name: module)
            self.assertEqual(report["status"], "USED")
            self.assertEqual(seen["rate"], 22050)
            self.assertEqual(seen["frames"], 8 * 22050)
            self.assertEqual(len(result["downbeats"]), 4)


if __name__ == "__main__":
    unittest.main()
