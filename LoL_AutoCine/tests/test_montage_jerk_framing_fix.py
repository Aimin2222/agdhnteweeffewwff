"""Jerk/framing root fixes (2026-12-11 PC: がくがくすぎ / 画角).

Synthetic fixtures only (no real player names).  Covers:
- janetto descent: filmed camera starts near the recording's
  overhead angle (52deg, 1.5x distance) and descends slowly;
- fixed_auto films at exactly 1x (no lolnam slow envelope) and
  with a wider FOV;
- auto capture films finale+highlight only (fix50 mixed:
  recording main + 3D accent);
- short (<0.3s) cutaway blinks are dropped, boundaries crossfade;
- vignette angle is faint, non-decreasing and capped
  (measured FFmpeg
  behaviour: larger angle = far stronger);
- take duration/frame allowance scales with shot length so a
  +1.887s finale take is not truncated.
"""
import math
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.camera import (CameraPlan, RigInfo, descent_dist_factor,
                         descent_elevation)
from montage_studio import media
from montage_studio.live_capture import (
    capture_selection, take_frame_allowance, take_overhead_allowance,
    validate_take)
from montage_studio.production_render import (
    MIN_CUTAWAY_FRAMES, _cutaway_graph, _effect_filters,
    cutaway_ranges)


def _plan(style="lolnam_cinema", **kw):
    plan = CameraPlan(
        style=style, intensity=0.6, kill_time=102.0,
        kill_times=(102.0,), third_dist=1300.0, third_elev=38.0,
        smart_composition=True,
        scene_keyframes=({"time": -2.0, "yaw": 0.0, "zoom": 0.0,
                          "fov": 0.0},
                         {"time": 1.6, "yaw": 4.0, "zoom": 0.0,
                          "fov": 0.0}),
        rig=RigInfo(mode="fps", third=True))
    plan.camera_control_mode = "fixed_auto"
    for key, value in kw.items():
        setattr(plan, key, value)
    return plan


class DescentTests(unittest.TestCase):
    def test_descent_endpoints_and_monotonic(self):
        self.assertAlmostEqual(descent_elevation(0.0, 34.0), 44.0)
        self.assertAlmostEqual(descent_elevation(1.0, 34.0), 34.0)
        values = [descent_elevation(u / 20, 34.0) for u in range(21)]
        self.assertTrue(all(a >= b for a, b in zip(values, values[1:])))
        # Zero angular velocity at both ends (quintic ease).
        self.assertLess(values[0] - values[1], values[9] - values[10])
        self.assertAlmostEqual(descent_dist_factor(0.0), 1.15)
        self.assertAlmostEqual(descent_dist_factor(1.0), 1.0)

    def test_pose_starts_overhead_and_descends(self):
        plan = _plan()
        start_offset, start_elev = plan.third_pose_at(100.0)
        end_offset, end_elev = plan.third_pose_at(103.6)
        self.assertGreater(start_elev, 40.0)
        self.assertLess(end_elev, 40.0)
        start_dist = math.sqrt(sum(v * v for v in start_offset))
        end_dist = math.sqrt(sum(v * v for v in end_offset))
        self.assertGreater(start_dist, end_dist * 1.05)

    def test_no_keyframes_no_descent(self):
        plan = _plan(scene_keyframes=())
        _, elev = plan.third_pose_at(100.0)
        self.assertLess(elev, 45.0)


class FixedAutoContractTests(unittest.TestCase):
    def test_fixed_auto_films_at_1x(self):
        for style in ("lolnam_cinema", "third_cinema", "cinema_top"):
            plan = _plan(style=style)
            for i in range(21):
                self.assertEqual(plan.speed_at(100.0 + i * 0.2), 1.0)

    def test_legacy_slow_envelope_kept_outside_fixed_auto(self):
        plan = _plan()
        plan.camera_control_mode = None
        self.assertLess(plan.speed_at(102.0), 1.0)

    def test_fixed_auto_fov_wider(self):
        plan = _plan()
        self.assertGreaterEqual(plan.fov_at(102.0), 64.0)
        legacy = _plan()
        legacy.camera_control_mode = None
        self.assertGreater(plan.fov_at(102.0), legacy.fov_at(102.0))


def _shot(sid, start, kills=1, length=216):
    events = [{"id": f"{sid}-{i}", "role": "kill",
               "output_frame": start + 120 + i * 10}
              for i in range(kills)]
    return {"shot_id": sid, "output_start": start,
            "output_end": start + length, "events": events}


def _hand_plan(shots):
    return {"shots": shots,
            "capture_handoff": {"shots": [
                {"shot_id": s["shot_id"],
                 "status": "WAIT_LIVE_EVIDENCE", "reason": None}
                for s in shots]}}


class AutoSelectionTests(unittest.TestCase):
    def test_mixed_finale_highlight_only_fix50(self):
        shots = [_shot("shot-001", 0), _shot("shot-002", 216),
                 _shot("shot-003", 432, kills=2),
                 _shot("shot-004", 648)]
        rows = capture_selection(_hand_plan(shots), "auto")
        # fix50 mixed: recording main, 3D accent on finale +
        # highlight only; other shots stay on the recording.
        self.assertEqual([r["selected"] for r in rows],
                         [False, False, True, True])
        self.assertEqual(rows[2]["capture_role"], "highlight")
        self.assertEqual(rows[3]["capture_role"], "finale")
        self.assertIsNone(rows[0]["capture_role"])
        self.assertIn("混合版", rows[0]["reason"])

    def test_tie_highlight_is_earliest(self):
        shots = [_shot("shot-001", 0), _shot("shot-002", 216),
                 _shot("shot-003", 432)]
        rows = capture_selection(_hand_plan(shots), "auto")
        # fix50 mixed: earliest highlight + finale filmed,
        # middle shot stays on the recording.
        self.assertEqual([r["selected"] for r in rows],
                         [True, False, True])
        self.assertEqual(rows[0]["capture_role"], "highlight")
        self.assertEqual(rows[2]["capture_role"], "finale")

    def test_all_scope_unchanged(self):
        shots = [_shot("shot-001", 0), _shot("shot-002", 216)]
        rows = capture_selection(_hand_plan(shots), "all")
        self.assertTrue(all(r["selected"] for r in rows))


class CutawayTests(unittest.TestCase):
    def test_short_tail_blink_dropped(self):
        shot = {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}
        # Protected (48,204); the 12-frame tail insert is gone.
        self.assertEqual(cutaway_ranges(shot), [(0, 48)])
        self.assertEqual(MIN_CUTAWAY_FRAMES, 18)

    def test_crossfade_graph(self):
        graph = _cutaway_graph([(0, 48), (300, 600)], 600)
        self.assertIn("fade=t=out", graph)
        self.assertIn("fade=t=in", graph)
        self.assertIn("alpha=1", graph)
        self.assertIn("[v]", graph)
        # Boundary-centred 0.30s crossfade (fix44): fade-in
        # starts 0.15s before frame 300 (5.0s), i.e. 4.85s.
        self.assertIn("st=4.850000", graph)
        self.assertIn("d=0.300", graph)


class VignetteTests(unittest.TestCase):
    def test_vignette_angle_faint_and_monotonic(self):
        shot = {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}
        angles = []
        for k in (0.1, 0.2, 0.5, 1.0):
            joined = " ".join(
                _effect_filters({"vignette_fx": k}, shot, (1920, 1080)))
            angle = float(joined.split("vignette=angle=")[1][:5])
            angles.append(angle)
        # fix31: angle rises then saturates at the faint cap
        # (0.18), so it is non-decreasing rather than strictly
        # increasing across the whole strength range.
        self.assertTrue(all(a <= b for a, b in zip(angles, angles[1:])))
        self.assertLess(angles[0], angles[1])
        self.assertLessEqual(max(angles), 0.10 + 1e-9)
        # Auto strengths stay in the faint measured range.
        self.assertLess(angles[1], 0.40)


class TakeAllowanceTests(unittest.TestCase):
    def test_allowance_scales(self):
        self.assertEqual(take_overhead_allowance(1.8), 1.0)
        self.assertGreater(take_overhead_allowance(6.383), 1.887)
        self.assertEqual(take_frame_allowance(108), 60)
        self.assertGreater(take_frame_allowance(383), 113)

    def test_long_finale_take_passes(self):
        # PC shape: 6.383s shot, 8.270s take (+1.887s), event
        # sync correctable.  Must not truncate.
        ff, fp = media.tools()
        n = 383
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "shot-003-capture.mp4"
            frames = n + 113
            media.call([ff, "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc=size=320x180:rate=60:"
                        f"duration={frames / 60}",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-threads", "3", raw])
            wav = raw.with_suffix(".wav")
            with wave.open(str(wav), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(48000)
                writer.writeframes(b"\x00\x00" * 48000 * 10)
            take = SimpleNamespace(
                rig=SimpleNamespace(mode="fps", fell_back=False,
                                    third=True),
                cam_errors=0, duration=8.270,
                qa_event_times=[(2.0 + 0.354, 0.0)],
                audio_path=wav, audio_offset=0.05)
            request = SimpleNamespace(
                expected_frames=n, start=100.0,
                kills=[SimpleNamespace(time=102.0)])
            info = validate_take(take, raw, request, ff, fp)
            self.assertEqual(info["status"],
                             "PASS_CAPTURE_MEASUREMENT_ONLY")
            self.assertAlmostEqual(
                info["duration_overhead_seconds"], 1.887, places=3)


if __name__ == "__main__":
    unittest.main()
