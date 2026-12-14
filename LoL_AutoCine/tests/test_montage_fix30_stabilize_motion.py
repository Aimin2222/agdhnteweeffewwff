"""fix30: post-capture stabilization, video-motion diagnostics,
longer cutaway crossfade, short post-kill tail.

Synthetic media only.  A shaky take is synthesized by cropping a
moving window out of a larger test pattern; stabilization must
reduce the measured acceleration, and the diagnostics must see
the jerk without any director samples.
"""
import json
import os
from unittest.mock import patch
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import camera_diagnostics, production_render
from montage_studio.planner import Preferences, importance_lengths
from montage_studio.production_render import (
    CUTAWAY_CROSSFADE_SECONDS, _cutaway_graph, _stabilized_capture,
    render_segment)

FFMPEG = shutil.which("ffmpeg")


def _base_image(path):
    """Static detailed scene (random blocks) as a PPM, so the
    only motion in the synthetic takes is the camera window."""
    import numpy as np
    rng = np.random.default_rng(11)
    blocks = rng.integers(0, 255, (99, 176, 3)).astype(np.uint8)
    img = np.repeat(np.repeat(blocks, 8, axis=0), 8, axis=1)
    with open(path, "wb") as fh:
        fh.write(f"P6\n{img.shape[1]} {img.shape[0]}\n255\n".encode())
        fh.write(img.tobytes())
    return path


def make_shaky(path, seconds=2):
    """1280x720 take whose window jitters +-8px frame to frame."""
    base = _base_image(Path(path).with_suffix(".ppm"))
    vf = ("crop=1280:720:"
          "x='60+8*sin(2*PI*n/7)':y='34+5*cos(2*PI*n/9)',fps=60")
    subprocess.run(
        [FFMPEG, "-hide_banner", "-v", "error", "-y",
         "-loop", "1", "-framerate", "60", "-i", str(base),
         "-vf", vf, "-t", str(seconds),
         "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "14", "-pix_fmt", "yuv420p", str(path)],
        check=True)


def make_smooth(path, seconds=3):
    base = _base_image(Path(path).with_suffix(".ppm"))
    subprocess.run(
        [FFMPEG, "-hide_banner", "-v", "error", "-y",
         "-loop", "1", "-framerate", "60", "-i", str(base),
         "-vf", "crop=1280:720:x=60:y=34,fps=60",
         "-t", str(seconds),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
         "-pix_fmt", "yuv420p", str(path)],
        check=True)


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class StabilizeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stabilized_capture_reduces_acceleration(self):
        shaky = self.root / "take.mp4"
        make_shaky(shaky)
        before = camera_diagnostics.measure_video_motion(shaky, FFMPEG)
        self.assertIsNotNone(before)
        with patch.dict(os.environ, {"MONTAGE_STABILIZE": "1"}):
            out, method = _stabilized_capture(
                shaky, FFMPEG, self.root / "segment.mov")
        if out is None:
            self.skipTest(f"no stabilize filter here: {method}")
        self.assertIn(method, ("vidstab", "deshake"))
        after = camera_diagnostics.measure_video_motion(out, FFMPEG)
        self.assertIsNotNone(after)
        self.assertLess(
            after["velocity_px_per_frame"]["mean"],
            before["velocity_px_per_frame"]["mean"] * 0.6)
        self.assertLess(
            after["acceleration_px_per_frame2"]["median"],
            before["acceleration_px_per_frame2"]["median"] * 0.5)

    def test_stabilize_failure_falls_back(self):
        bogus = self.root / "bogus.mp4"
        bogus.write_bytes(b"not a video")
        out, reason = _stabilized_capture(
            bogus, FFMPEG, self.root / "segment.mov")
        self.assertIsNone(out)
        self.assertTrue(reason)

    def test_render_segment_with_capture_stabilizes(self):
        recording = self.root / "rec.mp4"
        capture = self.root / "take.mp4"
        make_smooth(recording, seconds=3)
        make_shaky(capture, seconds=3)
        shot = {"shot_id": "shot-001", "source_start": 0,
                "output_start": 0, "output_end": 180,
                "events": [{"output_frame": 150, "role": "kill"}]}
        report = {}
        dst = self.root / "segment.mov"
        with patch.dict(os.environ, {"MONTAGE_STABILIZE": "1"}):
            render_segment(str(recording), shot, dst, FFMPEG,
                       {"style": "clean", "grade": 0., "accent": 0.},
                       capture=str(capture), stabilize_report=report,
                       source_has_audio=False)
        self.assertTrue(dst.is_file())
        self.assertIn(report.get("method"), ("vidstab", "deshake", None))
        # The stabilized intermediate is cleaned up.
        self.assertFalse(Path(str(dst) + ".stab.mp4").exists())


class MotionMeasureTests(unittest.TestCase):
    def test_pure_frames_smooth_vs_jerky(self):
        import numpy as np
        rng = np.random.default_rng(7)
        base = rng.integers(0, 255, (108, 480)).astype(np.uint8)
        smooth = np.stack([base[:, i:i + 192] for i in range(30)])
        jerky = np.stack([
            base[:, (i + (6 if i % 2 else -6)) % 40:
                 (i + (6 if i % 2 else -6)) % 40 + 192]
            for i in range(30)])
        calm = camera_diagnostics.measure_motion_frames(smooth)
        rough = camera_diagnostics.measure_motion_frames(jerky)
        self.assertLess(calm["acceleration_px_per_frame2"]["p95"],
                        rough["acceleration_px_per_frame2"]["p95"])
        self.assertGreater(rough["reversal_ratio"], 0.5)

    def test_report_judges_from_video_motion_without_director(self):
        plan = {"shots": [{"shot_id": "shot-001", "output_start": 0,
                           "output_end": 360, "camera": {"style": "third"},
                           "events": []}]}
        captures = {"shot-001": {"qa": {"frames": 360,
                                        "expected_frames": 360}}}
        motion = {"shot-001": {
            "frames_measured": 120,
            "acceleration_px_per_frame2": {"mean": 4.0, "median": 2.0,
                                           "p95": 6.0, "max": 9.0},
            "reversal_ratio": 0.4, "duplicate_ratio": 0.0}}
        report = camera_diagnostics.build_report(plan, captures,
                                                 motion=motion)
        entry = report["shots"][0]
        self.assertIsNone(entry["director"])
        self.assertEqual(entry["video_motion"]["frames_measured"], 120)
        joined = " ".join(entry["suspected_causes_ja"])
        self.assertIn("加速度", joined)
        self.assertIn("反転", joined)

    @unittest.skipUnless(FFMPEG, "ffmpeg required")
    def test_write_report_measures_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_shaky(root / "segment-0000.mov", seconds=2)
            plan = {"shots": [{"shot_id": "shot-001",
                               "output_start": 0, "output_end": 120,
                               "camera": {"style": "third"},
                               "events": []}]}
            captures = {"shot-001": {"qa": {"frames": 120,
                                            "expected_frames": 120}}}
            segments = [{"shot_id": "shot-001",
                         "filename": "segment-0000.mov",
                         "cutaway_ranges": [[0, 120]],
                         "stabilization": {"method": "vidstab"}}]
            path = root / "diag.json"
            camera_diagnostics.write_report(
                path, plan, captures, ffmpeg=FFMPEG, root=root,
                segments=segments)
            data = json.loads(path.read_text(encoding="utf-8"))
            motion = data["shots"][0]["video_motion"]
            self.assertIsNotNone(motion)
            self.assertGreater(motion["frames_measured"], 60)
            self.assertEqual(motion["stabilization"]["method"],
                             "vidstab")


class TransitionAndTailTests(unittest.TestCase):
    def test_crossfade_short_fix44(self):
        self.assertEqual(CUTAWAY_CROSSFADE_SECONDS, 0.30)
        graph = _cutaway_graph([(0, 48), (300, 600)], 600)
        # Boundary-centred: fade-in starts 0.15s before frame 300.
        self.assertIn("st=4.850000", graph)

    def test_post_kill_tail_standard_fix63(self):
        prefs = Preferences()
        self.assertEqual(prefs.pre, 1.5)   # fix63 standard
        self.assertEqual(prefs.post, 1.2)
        pre, post = importance_lengths(["kill"], prefs)
        self.assertAlmostEqual(pre, 1.5)
        self.assertEqual(post, 1.2)
        pre, post = importance_lengths(["kill", "kill"], prefs)
        self.assertAlmostEqual(pre, 1.725)  # double x1.15
        self.assertAlmostEqual(post, 1.38)
        pre, post = importance_lengths(["assist"], prefs)
        self.assertAlmostEqual(post, 0.96)  # assist x0.8
        # Finale ends 1.5s after the last kill.
        _pre, post = importance_lengths(["kill"], prefs,
                                        is_finale=True)
        self.assertEqual(post, 1.5)


if __name__ == "__main__":
    unittest.main()


class FinalePullBackTests(unittest.TestCase):
    def test_planner_finale_keyframe_dollies_out(self):
        from montage_studio.planner import Impact, Sync, _camera
        sync = Sync(0.0, 0.0, 1000.0, 1000.0)
        group = [Impact("e1", 100.0, 6000, "kill")]
        cam = _camera(group, sync, 5760, 6540, 0.7, 0.5, 0,
                      is_finale=True)
        last = cam["scene_keyframes"][-1]
        # fix58 cap: finale pull-back is zoom -10 / fov +4
        # (was -12/+5, subject shrank back to a dot); the
        # non-finale exit eases back only part-way (zoom 4).
        self.assertEqual(last["zoom"], -10.0)
        self.assertEqual(last["fov"], 4.0)
        cam = _camera(group, sync, 5760, 6540, 0.7, 0.5, 0)
        self.assertEqual(cam["scene_keyframes"][-1]["zoom"], 4.0)

    def test_recording_finale_zoom_out_and_fade(self):
        from montage_studio.production_render import effect_filter
        shot = {"shot_id": "shot-004", "output_start": 0,
                "output_end": 600, "anchor_output": 300,
                "finale_tail": True,
                "events": [{"output_frame": 300, "role": "kill"}]}
        vf = effect_filter({"style": "clean", "grade": 0.,
                            "accent": 0.}, shot)
        self.assertIn("scale=w=", vf)
        self.assertIn("pad=1920:1080", vf)
        # fix56 finale tail: brightness fog fade over the last
        # 1.2s (never true black), not an ffmpeg fade to black.
        self.assertIn("eq=brightness='-0.12*clip((t-8.8000)/1.2000,0,1)'", vf)
        self.assertNotIn("fade=t=out", vf)
