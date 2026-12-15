"""fix85: shot-001 hard camera QA (PC 2026-12-15 18:24).

The AI push_in opening shot failed camera QA with one hard
velocity_change after every gentler re-solve, and the old
plan_index==0 raise killed the whole production.

Root cause reproduced synthetically: the victim joined the
framing set at full strength in one key at kill-1.6s, so the
hard distance floor jumped hundreds of units in one interval
(separation ~1200 -> velocity_change 617 > 600 hard ceiling at
exactly kill-1.6s; the sigma ladder cannot calm a floor
discontinuity).  The victim's framing requirement now fades in
with the normalised focus ramp (smoothstep), reaching full
strength across the kill, so the victim-in-frame guarantee at
the kill is unchanged but the floor itself is smooth.

Safety net: the fix84 recording fill now also applies to
shot-001 (only scope=changed, or a first shot with no recording
material, still stops).

DeepSeek preset keys: smoothstep both sides of the kill plus a
settle hold at the shot head, and a velocity-profile diagnostic.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio.camera_presets import (
    PRESET_NAMES, compute_velocity_profile, generate_preset_keys,
    resolve_preset)
from montage_studio.camera_solver import framing_required_distance
from montage_studio.live_capture import capture_shots
from montage_studio.sequence_capture import (
    build_sequence_keyframes, make_camera_plan)
import importlib
_truncate = importlib.import_module("test_montage_truncate_export")
OPTS = _truncate.OPTS
hand_plan = _truncate.hand_plan

START, END, KILL = 160.0, 167.0, 165.4


def _solve(separation, preset):
    samples = [(START + i * 0.05,
                (5000 + 320 * i * 0.05, 0.0,
                 5000 + 180 * i * 0.05)) for i in range(141)]
    victim = [(KILL, [(KILL - 2 + i * 0.05,
                       (5000 + separation
                        + 320 * (KILL - 2 + i * 0.05 - START), 0.0,
                        5000 + 180 * (KILL - 2 + i * 0.05 - START)))
                      for i in range(91)])]
    params = resolve_preset(preset)[1] if preset else {}
    tpl = SimpleNamespace(
        style="lolnam_cinema", intensity="natural",
        motion_arc=params.get("motion_arc", 8.0),
        motion_dolly=params.get("motion_dolly", 2.0),
        motion_profile="smooth",
        third_dist=params.get("third_dist", 1080.0),
        third_elev=params.get("third_elev", 38.0),
        scene_keyframes=None, smart_composition=True)
    for key in ("elev_start", "elev_end", "dist_start", "dist_end"):
        if key in params:
            setattr(tpl, key, params[key])
    plan = make_camera_plan(
        tpl, SimpleNamespace(team="RED"),
        [SimpleNamespace(time=KILL)], START, END)
    diag = {}
    build_sequence_keyframes(
        samples, plan, START, END, victim_tracks=victim,
        min_elevation_deg=40.0, kill_times=[KILL],
        diagnostics=diag)
    return diag["qa_gate"]


class VictimFramingFadeTest(unittest.TestCase):
    def test_far_victim_no_hard_velocity_change(self):
        # Separation 1200 reproduced the PC failure exactly
        # (hard velocity_change 617 at kill-1.6s) before fix85;
        # 1600 was hard x2.  Both must now be hard-free for the
        # rule camera and the AI presets shot-001/finale used.
        for separation in (1200, 1600):
            for preset in (None, "push_in", "low_hero"):
                gate = _solve(separation, preset)
                self.assertEqual(
                    gate["hard_violation_count"], 0,
                    (separation, preset, gate["violations"][:3]))

    def test_framing_scale_fades_requirement(self):
        offset = (0.0, 800.0, -800.0)
        focus = (0.0, 0.0, 0.0)
        points = [(0.0, 0.0, 0.0), (1200.0, 0.0, 0.0)]
        full = framing_required_distance(offset, focus, points, 58.0)
        faded = framing_required_distance(
            offset, focus, points, 58.0, scales=[1.0, 0.0])
        half = framing_required_distance(
            offset, focus, points, 58.0, scales=[1.0, 0.5])
        self.assertGreater(full, faded)
        self.assertLess(faded, half)
        self.assertLess(half, full)
        # Scale 1 everywhere is the pre-fix85 behaviour.
        self.assertEqual(
            full, framing_required_distance(
                offset, focus, points, 58.0, scales=[1.0, 1.0]))


class PresetKeysSmoothTest(unittest.TestCase):
    def test_settle_hold_and_smooth_both_sides(self):
        for name in PRESET_NAMES:
            keys = generate_preset_keys(
                name, kill_rel=5.4, total_dur=7.0,
                is_first_shot=True)
            # Settle hold: opening keys do not move.
            self.assertEqual(keys[0]["yaw"], keys[5]["yaw"], name)
            self.assertEqual(keys[0]["dist"], keys[5]["dist"], name)
            profile = compute_velocity_profile(keys)
            self.assertEqual(
                profile["velocity_change_frames"], 0, name)
            self.assertLess(
                profile["max_acceleration_deg_per_s2"], 150.0, name)

    def test_velocity_profile_detects_jump(self):
        keys = [{"t": i / 60.0, "yaw": 0.0, "pitch": 40.0,
                 "dist": 1200.0} for i in range(10)]
        keys[5]["yaw"] = 5.0
        profile = compute_velocity_profile(keys)
        self.assertGreater(profile["velocity_change_frames"], 0)


class FirstShotRecordingFallbackTest(unittest.TestCase):
    def test_failed_first_shot_filled_by_recording(self):
        helper = _truncate.CaptureTruncationTests()
        _truncate.CaptureTruncationTests.setUpClass()
        calls = []

        def record(*args):
            calls.append(args[7].name)
            take = helper._record_ok(*args)
            if len(calls) == 1:
                take.duration = 0.2  # shot-001 unusable
            return take

        p = hand_plan()
        original_duration = p["duration_frames"]
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            project = helper._project(root)
            recording = root / "recording.mp4"
            recording.write_bytes(b"synthetic")
            project["recording"] = str(recording)
            with mock.patch.dict(
                    os.environ, {"MONTAGE_GAME_RECORDING": "0"}):
                results = capture_shots(
                    project, p, OPTS, root, helper.ff, helper.fp,
                    backend=helper._backend(record),
                    progress=log.append)
        # shot-001 filled by recording at render, shot-002
        # filmed, plan/duration intact, no truncation, and the
        # production did not die on the first shot.
        self.assertEqual(sorted(results), ["shot-002"])
        self.assertEqual([s["shot_id"] for s in p["shots"]],
                         ["shot-001", "shot-002"])
        self.assertEqual(p["duration_frames"], original_duration)
        self.assertNotIn("truncation", p)
        fallback = p.get("capture_recording_fallback") or []
        self.assertEqual([r["shot_id"] for r in fallback],
                         ["shot-001"])
        self.assertTrue(any("録画映像で補い" in m for m in log))


if __name__ == "__main__":
    unittest.main()
