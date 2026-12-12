"""Camera/timeline HOLD regression for clip-folder shots.

PC 2026-12-11 23:35: folder load and same-match OK, then all four
shots held with "camera and timeline disagree".  Cause: the camera
window written by apply_clip_sources used unquantised material
bounds, while the capture bridge derives the window from the first
event's file-local frame; with arbitrary decimal kill/clip times
the two differ by up to a frame, far beyond TIME_EPS.

Synthetic data only: four kill shots, buffer clips (33.8s file /
11.6s declared window, kill in the latter half), non-aligned
decimal times throughout.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.capture_bridge import draft_handoff
from montage_studio.dor_clips import apply_clip_sources, build_clips
from montage_studio.planner import FPS, Sync

KILLS = [112.637, 248.291, 465.733, 812.419]


def _plan_and_spec():
    shots = []
    clips = []
    assignments = {}
    cursor = 0
    for i, kill in enumerate(KILLS):
        eid = str(11 + i)
        start = int(round((kill - 2.0) * FPS))
        end = int(round((kill + 1.6) * FPS))
        shots.append({
            "shot_id": f"shot-{i + 1:03d}",
            "source_start": start, "source_end": end,
            "output_start": cursor, "output_end": cursor + end - start,
            "anchor_event": eid,
            "anchor_output": cursor + int(round(kill * FPS)) - start,
            "events": [{"id": eid, "match_time": kill, "role": "kill",
                        "source_frame": int(round(kill * FPS)),
                        "output_frame": cursor + int(round(kill * FPS))
                        - start}],
            "camera": {
                "status": "PLANNED_NOT_CAPTURED",
                "style": "third_cinema", "target_lock": True,
                "first_event_match_time": kill,
                "capture_start_match_time": round(start / FPS, 5),
                "capture_end_match_time": round(end / FPS, 5),
                "scene_keyframes": [
                    {"time": round(start / FPS - kill, 5), "yaw": -3.0,
                     "zoom": 0.0, "fov": 0.0},
                    {"time": 0.0, "yaw": 5.0, "zoom": 2.0, "fov": 0.0},
                    {"time": round(end / FPS - kill, 5), "yaw": 8.0,
                     "zoom": 0.0, "fov": 0.0}],
            },
        })
        cursor += end - start
        name = f"DOR clip{i + 1}.mp4"
        clip_end = kill + 5.913
        clip = build_clips(
            [(name, "Kill", kill - 5.687, clip_end, [int(eid)])],
            {name: kill - 5.757}, "/nonexistent",
            durations={name: 33.8})[0]
        clip["file_exists"] = True
        clips.append(clip)
        assignments[eid] = {"state": "clip_main", "clip": name}
    plan = {"schema": "AC_MONTAGE_PLAN_V1", "fps": FPS,
            "duration_frames": cursor, "warnings": [], "shots": shots}
    return plan, {"clips": clips, "full": None,
                  "assignments": assignments}


class CameraTimelineClipTests(unittest.TestCase):
    def test_four_buffer_clip_shots_pass_handoff(self):
        plan, spec = _plan_and_spec()
        apply_clip_sources(plan, spec)
        self.assertEqual(len(plan["shots"]), 4)
        for shot, kill in zip(plan["shots"], KILLS):
            self.assertEqual(shot["source_kind"], "clip")
            # Kill sits in the latter half of the buffer file.
            self.assertGreater(
                shot["events"][0]["source_frame"] / FPS, 20.0)
            camera = shot["camera"]
            self.assertAlmostEqual(
                camera["first_event_match_time"], kill)
            self.assertLess(camera["capture_start_match_time"], kill)
            self.assertGreater(camera["capture_end_match_time"], kill)
            for key in camera["scene_keyframes"]:
                self.assertGreaterEqual(
                    key["time"] + kill,
                    camera["capture_start_match_time"] - 0.02)
                self.assertLessEqual(
                    key["time"] + kill,
                    camera["capture_end_match_time"] + 0.02)
        sync = Sync(match0=0.0, video0=0.0, match1=1133.6,
                    video1=1133.6)
        handoff = draft_handoff(plan, sync, True)
        self.assertEqual(
            [s["status"] for s in handoff["shots"]],
            ["WAIT_LIVE_EVIDENCE"] * 4, handoff["shots"])

    def test_hold_reason_is_japanese_with_measured_values(self):
        plan, spec = _plan_and_spec()
        apply_clip_sources(plan, spec)
        plan["shots"][0]["camera"]["capture_start_match_time"] += 5.0
        sync = Sync(match0=0.0, video0=0.0, match1=1133.6,
                    video1=1133.6)
        handoff = draft_handoff(plan, sync, True)
        reason = handoff["shots"][0]["reason"]
        self.assertIn("撮影計画HOLD", reason)
        self.assertIn("実測", reason)
        self.assertIn("素材を読み込み直して", reason)


if __name__ == "__main__":
    unittest.main()
