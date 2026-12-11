"""Clip sync (33.8s file / 11.6s window) + capture HOLD regression.

Synthetic data only.  Measured shape (2026-12-11): recOffsetSec
106.0, clipEndTime 117.6, kill at 112.6, real file 33.8s ending at
clipEndTime, so the kill sits about 28.8s into the file.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.capture_bridge import draft_handoff
from montage_studio.dor_clips import apply_clip_sources, build_clips
from montage_studio.planner import FPS, Sync


def _clip(tmp="clip.mp4"):
    return build_clips(
        [(tmp, "Kill", 106.0, 117.6, [7])],
        {tmp: 105.93}, "/nonexistent",
        durations={tmp: 33.8})[0]


class ClipSyncTests(unittest.TestCase):
    def test_long_buffer_file_ends_at_clip_end(self):
        clip = _clip()
        self.assertEqual(clip["sync_basis"], "clip_end_minus_duration")
        self.assertAlmostEqual(clip["start_match"], 117.6 - 33.8)
        # Kill at 112.6 is near the end of the file, not at 6.7s.
        self.assertAlmostEqual(112.6 - clip["start_match"], 28.8)

    def test_matching_length_keeps_offset_sec(self):
        clip = build_clips(
            [("c.mp4", "Kill", 106.0, 117.6, [7])],
            {"c.mp4": 105.93}, "/nonexistent",
            durations={"c.mp4": 11.7})[0]
        self.assertEqual(clip["sync_basis"], "offsetSec")
        self.assertAlmostEqual(clip["start_match"], 105.93)


def _plan():
    kill = 112.6
    start = int((kill - 2.0) * FPS)
    end = int((kill + 1.6) * FPS)
    return {
        "schema": "AC_MONTAGE_PLAN_V1", "fps": FPS,
        "duration_frames": end - start, "warnings": [],
        "shots": [{
            "shot_id": "shot-001", "source_start": start,
            "source_end": end, "output_start": 0,
            "output_end": end - start, "anchor_event": "7",
            "anchor_output": int(kill * FPS) - start,
            "events": [{"id": "7", "match_time": kill, "role": "kill",
                        "source_frame": int(kill * FPS),
                        "output_frame": int(kill * FPS) - start}],
            "camera": {
                "status": "PLANNED_NOT_CAPTURED",
                "style": "third_cinema", "target_lock": True,
                "first_event_match_time": kill,
                "capture_start_match_time": kill - 2.0,
                "capture_end_match_time": kill + 1.6,
                "scene_keyframes": [
                    {"time": -2.0, "yaw": 0.0, "zoom": 0.0, "fov": 0.0},
                    {"time": 0.0, "yaw": 5.0, "zoom": 2.0, "fov": 0.0},
                    {"time": 1.6, "yaw": 8.0, "zoom": 0.0, "fov": 0.0}],
            },
        }],
    }


class CaptureHandoffTests(unittest.TestCase):
    def test_clip_shot_passes_handoff(self):
        clip = _clip()
        clip["file_exists"] = True
        plan = _plan()
        apply_clip_sources(plan, {
            "clips": [clip], "full": None,
            "assignments": {"7": {"state": "clip_main",
                                  "clip": "clip.mp4"}}})
        shot = plan["shots"][0]
        self.assertEqual(shot["source_kind"], "clip")
        # File-local kill position about 28.8s.
        self.assertAlmostEqual(
            shot["events"][0]["source_frame"] / FPS, 28.8, delta=0.05)
        sync = Sync(match0=0.0, video0=0.0, match1=1133.6,
                    video1=1133.6)
        handoff = draft_handoff(plan, sync, True)
        self.assertEqual(handoff["shots"][0]["status"],
                         "WAIT_LIVE_EVIDENCE")
        self.assertAlmostEqual(handoff["shots"][0]["start"], 110.6,
                               delta=0.05)


if __name__ == "__main__":
    unittest.main()
