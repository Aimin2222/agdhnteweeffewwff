"""validate_take duration allowance (2026-12-11 PC measurement).

Filming reached shot 5/11 with camera OK, audio OK and event sync
within 0.023s, then stopped with "撮影実時間差HOLD": the recorded
wall-clock duration overshot the shot length by more than the old
symmetric 0.10s bound because of recorder start/stop overhead.
The event-sync delta is the primary timing evidence and the
renderer trims overshoot (trim=end_frame), so a longer take is
accepted within an overhead allowance; a short take (missing
footage) still stops.  HOLD messages carry measured/expected
values.
"""
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from montage_studio import media
from montage_studio.live_capture import validate_take
from montage_studio.planner import PlanError

FRAMES = 108  # 1.8s shot at 60fps
START = 100.0
KILL_TIME = 100.9


class ValidateTakeDurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ff, cls.fp = media.tools()

    def make_raw(self, root, frames):
        raw = root / "shot-001-capture.mp4"
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc=size=320x180:rate=60:duration={frames / 60}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-threads", "3", raw])
        wav = raw.with_suffix(".wav")
        with wave.open(str(wav), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(48000)
            writer.writeframes(b"\x00\x00" * 48000 * 3)
        return raw

    def take(self, root, duration, event_offset=0.9):
        return SimpleNamespace(
            rig=SimpleNamespace(mode="fps", fell_back=False, third=True),
            cam_errors=0, duration=duration,
            qa_event_times=[(event_offset, event_offset + 0.42)],
            audio_path=root / "shot-001-capture.wav", audio_offset=0.05)

    def request(self):
        return SimpleNamespace(
            expected_frames=FRAMES, start=START,
            kills=[SimpleNamespace(time=KILL_TIME)])

    def test_recorder_overhead_overshoot_passes(self):
        # Measured shape: 1.938s recorded for a 1.8s shot (+0.138s),
        # event sync well within tolerance, extra frames trimmed
        # by the renderer.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES + 8)
            info = validate_take(self.take(root, 1.938), raw,
                                 self.request(), self.ff, self.fp)
            self.assertEqual(info["status"],
                             "PASS_CAPTURE_MEASUREMENT_ONLY")
            self.assertAlmostEqual(info["duration_overhead_seconds"],
                                   0.138, places=3)

    def test_short_take_stops_with_measured_values(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES)
            with self.assertRaises(PlanError) as ctx:
                validate_take(self.take(root, 1.5), raw,
                              self.request(), self.ff, self.fp)
            message = str(ctx.exception)
            self.assertIn("撮影実時間不足HOLD", message)
            self.assertIn("実測1.500秒", message)
            self.assertIn("期待1.800秒", message)

    def test_far_too_long_take_stops_with_measured_values(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES)
            with self.assertRaises(PlanError) as ctx:
                validate_take(self.take(root, 2.6), raw,
                              self.request(), self.ff, self.fp)
            message = str(ctx.exception)
            self.assertIn("撮影実時間超過HOLD", message)
            self.assertIn("実測2.600秒", message)
            self.assertIn("+0.60秒", message)

    def test_event_sync_hold_shows_measured_values(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES)
            with self.assertRaises(PlanError) as ctx:
                validate_take(self.take(root, 1.85, event_offset=1.2),
                              raw, self.request(), self.ff, self.fp)
            message = str(ctx.exception)
            self.assertIn("撮影イベント同期差HOLD", message)
            self.assertIn("実測1.200秒", message)
            self.assertIn("期待0.900秒", message)
            self.assertIn("+0.300秒", message)

    def test_frame_hold_shows_measured_values(self):
        # Too few frames in the file even though duration claims OK.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = self.make_raw(root, FRAMES - 30)
            with self.assertRaises(PlanError) as ctx:
                validate_take(self.take(root, 1.85), raw,
                              self.request(), self.ff, self.fp)
            message = str(ctx.exception)
            self.assertIn("撮影フレーム数/速度HOLD", message)
            self.assertIn(f"期待{FRAMES}〜{FRAMES + 36}フレーム", message)
            self.assertIn("期待60fps", message)


if __name__ == "__main__":
    unittest.main()
