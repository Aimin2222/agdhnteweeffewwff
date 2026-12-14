"""fix63 single-frame glitch detect/repair + no-retake QA.

Pure detection on synthetic gray frames, plus real-FFmpeg
repair on a small synthetic MP4 (one white garbage frame in a
slowly moving gray picture).  Acceptance is by remaining
COUNT (0), never by ratio."""
import hashlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from montage_studio.camera_diagnostics import (
    analyze_single_frame_glitches,
    detect_and_repair_single_frame_glitches,
    detect_single_frame_glitches, measure_single_frame_glitches,
    measure_take_qa, repair_single_frame_glitches)
from montage_studio.game_recording import (
    score_game_recording_take)
from montage_studio.live_capture import (
    _accept_defect_warnings, _qa_and_repair_take)
from montage_studio.planner import PlanError
from montage_studio.production import _final_frame_flicker

FFMPEG = shutil.which("ffmpeg")


def gray_frames(values, size=100):
    return [bytes([v]) * size for v in values]


class DetectTests(unittest.TestCase):
    def test_single_garbage_frame_detected(self):
        values = [100] * 60
        values[30] = 220
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(values)),
            [30])

    def test_multiple_isolated_glitches(self):
        values = [100 + i // 10 for i in range(120)]
        for i in (20, 55, 90):
            values[i] = 240
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(values)),
            [20, 55, 90])

    def test_scene_cut_is_not_a_glitch(self):
        values = [60] * 30 + [180] * 30
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(values)), [])

    def test_gradual_motion_is_not_a_glitch(self):
        values = [50 + i for i in range(60)]
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(values)), [])

    def test_two_consecutive_garbage_frames_not_single(self):
        values = [100] * 60
        values[30] = values[31] = 220
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(values)), [])

    def test_threshold_boundary(self):
        at = [100] * 20
        at[10] = 115  # jump == 15, not > 15
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(at)), [])
        over = [100] * 20
        over[10] = 116
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(over)), [10])

    def test_first_and_last_frame_never_glitches(self):
        values = [240] + [100] * 58 + [240]
        self.assertEqual(
            detect_single_frame_glitches(gray_frames(values)), [])

    def test_analyze_count_cap_and_repairable(self):
        values = [100] * 120
        values[40] = 230
        stats = analyze_single_frame_glitches(gray_frames(values))
        self.assertEqual(stats["detected_count"], 1)
        self.assertTrue(stats["repairable"])
        # Alternating cameras: far too many to repair-mask.
        alternating = [100 if i % 2 == 0 else 220
                       for i in range(120)]
        stats = analyze_single_frame_glitches(
            gray_frames(alternating))
        self.assertGreater(stats["detected_count"], 40)
        self.assertFalse(stats["repairable"])
        self.assertLessEqual(stats["repair_max_count"], 90)


def make_video(path, frames=120, glitch_at=(), size=(160, 90),
               base=100, dark=False):
    """Slowly brightening gray video; glitch frames are white."""
    width, height = size
    raw = bytearray()
    for i in range(frames):
        value = 235 if i in glitch_at else (
            10 if dark else base + i // 6)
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
class RepairRealFfmpegTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_detect_and_repair_leaves_zero(self):
        video = make_video(self.root / "take.mp4",
                           glitch_at=(60,))
        before = measure_single_frame_glitches(video, FFMPEG)
        self.assertEqual(before["detected_count"], 1, before)
        self.assertEqual(before["glitch_frame_indices"], [60])
        result = detect_and_repair_single_frame_glitches(
            video, FFMPEG)
        self.assertEqual(result["detected_count"], 1)
        self.assertEqual(result["repaired_count"], 1)
        self.assertEqual(result["remaining_count"], 0)
        after = measure_single_frame_glitches(video, FFMPEG)
        self.assertEqual(after["detected_count"], 0)
        self.assertEqual(after["frames_measured"], 120)

    def test_clean_video_untouched_bit_for_bit(self):
        video = make_video(self.root / "clean.mp4")
        digest = hashlib.sha256(video.read_bytes()).hexdigest()
        result = detect_and_repair_single_frame_glitches(
            video, FFMPEG)
        self.assertEqual(result["detected_count"], 0)
        self.assertEqual(result["repaired_count"], 0)
        self.assertEqual(
            hashlib.sha256(video.read_bytes()).hexdigest(),
            digest)

    def test_repair_empty_indices_is_noop_and_bad_mode(self):
        video = make_video(self.root / "take.mp4",
                           glitch_at=(30,))
        result = repair_single_frame_glitches(video, FFMPEG, [])
        self.assertEqual(result["repaired_count"], 0)
        with self.assertRaises(ValueError):
            repair_single_frame_glitches(
                video, FFMPEG, [30], mode="smear")

    def test_unrepairable_count_raises(self):
        video = make_video(
            self.root / "alt.mp4",
            glitch_at=tuple(range(1, 120, 2)))
        with self.assertRaises(RuntimeError):
            detect_and_repair_single_frame_glitches(video, FFMPEG)

    def test_measure_take_qa_one_decode_shape(self):
        video = make_video(self.root / "take.mp4",
                           glitch_at=(60,))
        qa = measure_take_qa(video, FFMPEG, kill_frames=[60])
        self.assertEqual(qa["glitch_qa"]["detected_count"], 1)
        self.assertIn("duplicate_ratio", qa["duplicate_qa"])
        self.assertIn("buried_dark", qa["dark_qa"])
        self.assertEqual(qa["flicker_qa"]["window"],
                         "kill_pm_1.5s")


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class TakeQaNoRetakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.messages = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_qa_and_repair_take_repairs_in_place(self):
        video = make_video(self.root / "take.mp4",
                           glitch_at=(45, 80))
        qa = _qa_and_repair_take(
            video, FFMPEG, 0, 120, [60],
            self.messages.append, "shot-001：")
        self.assertEqual(qa["glitch_qa"]["detected_count"], 2)
        self.assertEqual(qa["glitch_qa"]["repaired_count"], 2)
        self.assertEqual(qa["glitch_qa"]["remaining_count"], 0)
        self.assertTrue(any("修復" in m for m in self.messages))

    def test_qa_dark_game_take_rejects_for_mode_switch(self):
        video = make_video(self.root / "dark.mp4", dark=True)
        with self.assertRaises(PlanError):
            _qa_and_repair_take(
                video, FFMPEG, 0, 120, [60],
                self.messages.append, "shot-001：",
                reject_dark=True)

    def test_accept_defect_warnings_records_not_retakes(self):
        info = {"duplicate_qa": {"duplicate_ratio": 0.40,
                                 "effective_fps": 36.0},
                "dark_qa": {"buried_dark": True}}
        _accept_defect_warnings(info, "shot-001",
                                self.messages.append)
        self.assertTrue(
            info["duplicate_qa"]["accepted_over_limit"])
        self.assertTrue(info["dark_qa"]["accepted_over_limit"])
        self.assertTrue(any("撮り直さず" in m
                            for m in self.messages))

    def test_game_scorer_never_recommends_regenerate(self):
        score = score_game_recording_take(
            frames=100, expected_frames=180, fps=30.0,
            duplicate_ratio=0.5, width=640, height=360)
        self.assertFalse(score["passed"])
        self.assertFalse(score["regenerate_recommended"])


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class FinalMp4GlitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.messages = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_final_passes_untouched(self):
        video = make_video(self.root / "final.mp4")
        digest = hashlib.sha256(video.read_bytes()).hexdigest()
        record = _final_frame_flicker(
            video, FFMPEG, self.messages.append)
        self.assertEqual(record["status"], "PASS", record)
        self.assertTrue(record["passed"])
        self.assertEqual(record["detected_count"], 0)
        self.assertEqual(
            hashlib.sha256(video.read_bytes()).hexdigest(),
            digest)

    def test_glitch_final_repaired_and_recorded(self):
        video = make_video(self.root / "final.mp4",
                           glitch_at=(70,))
        record = _final_frame_flicker(
            video, FFMPEG, self.messages.append)
        self.assertEqual(record["status"], "REPAIRED", record)
        self.assertTrue(record["passed"])
        self.assertEqual(record["detected_count"], 1)
        self.assertEqual(record["repaired_count"], 1)
        self.assertEqual(record["remaining_count"], 0)

    def test_unmeasurable_final_warns_never_raises(self):
        record = _final_frame_flicker(
            self.root / "missing.mp4", FFMPEG,
            self.messages.append)
        self.assertEqual(record["status"], "NOT_MEASURED")
        self.assertIsNone(record["passed"])


if __name__ == "__main__":
    unittest.main()
