"""fix61: smoothness first, occupancy hard cap, no black fade,
all-3D selection, roast GUI removed."""
import math
import pathlib
import unittest

from montage_studio.camera_solver import (
    choose_occlusion_yaw_offset, solve_camera, camera_qa_gate,
    YAW_RATE_MAX, PITCH_RATE_MAX)
from montage_studio.production_render import _plan_transitions
from montage_studio.live_capture import capture_selection

ROOT = pathlib.Path(__file__).resolve().parent.parent


def solve(victim_far=True, dash=False):
    n = 181
    times = [i / 60.0 for i in range(n)]
    targets, focus, offsets, fovs, framing, victims = [], [], [], [], [], []
    for i, t in enumerate(times):
        x = 300.0 * t + (250.0 if dash and t > 1.5 else 0.0)
        target = (x, 0.0, 0.0)
        victim = (x + 1400.0, 0.0, 300.0) if victim_far else (x + 300, 0, 0)
        targets.append(target)
        focus.append(tuple(target[a] + 0.5 * (victim[a] - target[a])
                           for a in range(3)))
        offsets.append((0.0, 900.0, 1100.0))
        fovs.append(45.0)
        framing.append([target, victim])
        victims.append(victim)
    return solve_camera(times, targets, focus, offsets, fovs,
                        kill_times=[2.0], framing_points=framing,
                        victim_points=victims)


class Fix61(unittest.TestCase):
    def test_framing_pullback_despite_occupancy_band(self):
        # fix63 reverses the fix61 hard cap: victim framing
        # is the hard constraint and occupancy is an upper
        # bound only, so a far victim pulls the camera back
        # below the band instead of leaving the frame.
        _, _, rows, diag = solve()
        self.assertGreater(diag["framing_required_distance_max"], 1500)
        self.assertIsNone(diag["distance_ceiling"])
        for row in rows:
            w = row["kill_weight"]
            hi = 0.14 + w * 0.06
            self.assertLessEqual(row["occupancy"], hi + 0.01, row)

    def test_centre_offset_within_framing_margin(self):
        # fix63: focus is the killer/victim blend exactly
        # (no centre clamp dragging it back); the subject
        # stays inside the 15% screen margin, i.e. centre
        # offset <= 0.70 of the half-frame.
        _, _, rows, _ = solve()
        self.assertLessEqual(max(r["centre_offset"] for r in rows), 0.70)

    def test_occlusion_offset_capped(self):
        off, scores = choose_occlusion_yaw_offset(
            [0.0] * 10, [44.0] * 10, [900.0] * 10,
            [(0, 0, 0)] * 10, [(1000, 0, 0)] * 10)
        self.assertLessEqual(abs(off), 22.5)
        self.assertTrue(all(abs(float(k)) <= 22.5 for k in scores))

    def test_calm_rates(self):
        self.assertLessEqual(YAW_RATE_MAX, 10.0)
        self.assertLessEqual(PITCH_RATE_MAX, 6.0)

    def test_dash_velocity_change_bounded(self):
        _, _, rows, _ = solve(victim_far=False, dash=True)
        vc = sorted(r["velocity_change"] for r in rows)
        self.assertLess(vc[int(0.95 * len(vc))], 200.0)

    def test_fade_never_through_black(self):
        plan = {"shots": [{"anchor_output": 300, "output_start": 0},
                          {"anchor_output": 600, "output_start": 330}],
                "auto_judgment": {"shots": [
                    {"presentation": {"transition":
                                      {"name": "fade", "duration": 0.2}}},
                    {"presentation": {"transition":
                                      {"name": "fadeblack",
                                       "duration": 0.2}}}]}}
        trans = _plan_transitions(plan)
        self.assertTrue(all(name in (None, "dissolve")
                            for name, _ in trans))

    def test_film_all_without_cutaway(self):
        shot = {"shot_id": "shot-001", "output_start": 0,
                "output_end": 100, "events": []}
        plan = {"shots": [shot, dict(shot, shot_id="shot-002")],
                "capture_handoff": {"shots": [
                    {"shot_id": "shot-001",
                     "status": "WAIT_LIVE_EVIDENCE"},
                    {"shot_id": "shot-002",
                     "status": "WAIT_LIVE_EVIDENCE"}]}}
        sel = capture_selection(plan, "auto", film_all=True)
        self.assertTrue(all(r["selected"] and r["filmable"]
                            for r in sel))

    def test_roast_gui_removed(self):
        text = (ROOT / "montage_studio" / "desktop.py").read_text(
            encoding="utf-8")
        self.assertNotIn("酷評", text)
        self.assertNotIn("roast", text.lower())


if __name__ == "__main__":
    unittest.main()


class Fix61Flicker(unittest.TestCase):
    def test_alternating_cameras_detected(self):
        from montage_studio.camera_diagnostics import (
            analyze_frame_flicker)
        a = bytes([200]) * 1000
        b = bytes([30]) * 1000
        stats = analyze_frame_flicker([a, b] * 20)
        self.assertTrue(stats["flicker"])

    def test_normal_motion_not_flicker(self):
        from montage_studio.camera_diagnostics import (
            analyze_frame_flicker)
        frames = [bytes([100 + i]) * 1000 for i in range(40)]
        self.assertFalse(analyze_frame_flicker(frames)["flicker"])

    def test_detach_before_recording(self):
        # fix63: selection is cleared entirely (selectionName
        # "", cameraAttached=False, cameraMode="fps") before
        # the one sequence POST, in sequence_capture; the
        # live_capture paths wire it in and restore after.
        seq = (ROOT / "montage_studio"
               / "sequence_capture.py").read_text(encoding="utf-8")
        self.assertIn("cameraAttached=False", seq)
        self.assertIn('selectionName=""', seq)
        self.assertIn('cameraMode="fps"', seq)
        live = (ROOT / "montage_studio"
                / "live_capture.py").read_text(encoding="utf-8")
        self.assertIn("clear_camera_selection(api)", live)
        self.assertIn("SequenceApiProxy(api,sequence)", live)
        self.assertIn("restore_camera_selection", live)
