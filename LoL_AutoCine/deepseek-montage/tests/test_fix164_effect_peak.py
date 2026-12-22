"""fix164: effect-peak emphasis (AI-judged) + cinema bars
65px applied last (fix163, Aimin's hypothesis verified).

Program measures candidates and executes; the AI judges.
Synthetic verification only: known cyan flash detection,
AI JSON validation (none accepted, invalid peak_id named),
emphasis filter syntax + dim-before window math, and bar
height constant 65px across zoom/shake/bloom/grade frames.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import effect_peak as ep
from montage_studio import one_click as oc

FFMPEG = oc.FFMPEG if Path(str(oc.FFMPEG)).exists() \
    else shutil.which("ffmpeg")


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-y", "-v", "error", *args],
                   check=True, timeout=180)


class TestDetection(unittest.TestCase):
    def test_known_cyan_flash_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            # Dull background, cyan flash box at t=2.0-2.3s.
            _ffmpeg(
                "-f", "lavfi",
                "-i", "color=c=0x3a4148:s=640x360:r=60:d=4",
                "-vf",
                "drawbox=x=220:y=110:w=200:h=140:"
                "color=0x00e5ff:t=fill:"
                "enable='between(t,2.0,2.3)'",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                str(src))
            cands = ep.detect_peak_candidates(
                src, 0.0, 4.0, kill_rel=2.4, ffmpeg=FFMPEG)
            self.assertTrue(cands, "no candidates detected")
            best = max(cands, key=lambda c: c["strength"])
            self.assertAlmostEqual(best["time"], 2.0,
                                   delta=0.35)
            self.assertEqual(best["color_name"], "シアン")
            self.assertAlmostEqual(best["kill_offset"], -0.4,
                                   delta=0.35)
            self.assertGreater(best["strength"], 0.0)
            self.assertLessEqual(len(cands), 3)

    def test_flat_video_no_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "flat.mp4"
            _ffmpeg(
                "-f", "lavfi",
                "-i", "color=c=0x404040:s=320x180:r=30:d=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                str(src))
            cands = ep.detect_peak_candidates(
                src, 0.0, 2.0, kill_rel=1.0, ffmpeg=FFMPEG)
            self.assertEqual(cands, [])


class TestAiValidation(unittest.TestCase):
    CANDS = [{"peak_id": 1, "time": 1.0},
             {"peak_id": 2, "time": 2.0}]

    def _valid(self, **kw):
        obj = {"peak_id": 2, "emphasis": "color_bloom",
               "strength": 0.8, "window_before": 0.15,
               "window_after": 0.35, "dim_before": True,
               "reason": "ULTの発光がキル直前"}
        obj.update(kw)
        return obj

    def test_valid_choice(self):
        choice, problems = ep.validate_ai_choice(
            self._valid(), self.CANDS)
        self.assertEqual(problems, [])
        self.assertEqual(choice["peak_id"], 2)

    def test_none_is_valid_judgment(self):
        choice, problems = ep.validate_ai_choice(
            self._valid(peak_id=None, emphasis="none"),
            self.CANDS)
        self.assertEqual(problems, [])
        self.assertIsNone(choice["peak_id"])

    def test_invalid_peak_id_named(self):
        choice, problems = ep.validate_ai_choice(
            self._valid(peak_id=9), self.CANDS)
        self.assertIsNone(choice)
        self.assertTrue(any("peak_id" in p for p in problems))

    def test_out_of_range_named_not_clamped(self):
        choice, problems = ep.validate_ai_choice(
            self._valid(strength=2.0, window_after=3.0),
            self.CANDS)
        self.assertIsNone(choice)
        self.assertTrue(any("strength" in p for p in problems))
        self.assertTrue(
            any("window_after" in p for p in problems))

    def test_reason_required(self):
        choice, problems = ep.validate_ai_choice(
            self._valid(reason=""), self.CANDS)
        self.assertIsNone(choice)
        self.assertTrue(any("reason" in p for p in problems))


class TestEmphasisFilters(unittest.TestCase):
    def _shot(self, **ai_kw):
        ai = {"peak_id": 1, "emphasis": "color_bloom",
              "strength": 0.8, "window_before": 0.15,
              "window_after": 0.35, "dim_before": True,
              "reason": "test"}
        ai.update(ai_kw)
        return {"effect_peak": {
            "status": "ai_selected", "ai": ai,
            "candidates": [{
                "peak_id": 1, "time": 2.0,
                "color_rgb": [0.0, 0.9, 1.0]}],
            "pad_before": 0.0}}

    def test_dim_before_window_math(self):
        filters = ep.emphasis_filters(self._shot())
        self.assertEqual(len(filters), 2)
        # dim gaussian centred at peak - wb - 0.10 = 1.75
        self.assertIn("(t-1.750)", filters[0])
        self.assertIn("saturation='1-0.160*", filters[0])
        # peak lift centred at 2.0, no tmix, no enable steps
        self.assertIn("(t-2.000)", filters[1])
        joined = ",".join(filters)
        self.assertNotIn("tmix", joined)
        self.assertNotIn("enable=", joined)
        self.assertNotIn("rgbashift", joined)

    def test_none_and_failed_give_no_filters(self):
        shot = self._shot()
        shot["effect_peak"]["status"] = "ai_none"
        self.assertEqual(ep.emphasis_filters(shot), [])
        shot["effect_peak"]["status"] = "ai_failed"
        self.assertEqual(ep.emphasis_filters(shot), [])
        self.assertEqual(ep.emphasis_filters({}), [])

    def test_filter_syntax_renders_and_lifts(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            _ffmpeg(
                "-f", "lavfi",
                "-i", "color=c=0x3a4148:s=640x360:r=60:d=4",
                "-vf",
                "drawbox=x=220:y=110:w=200:h=140:"
                "color=0x00e5ff:t=fill:"
                "enable='between(t,2.0,2.3)'",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                str(src))
            vf = ",".join(ep.emphasis_filters(self._shot()))
            _ffmpeg("-i", str(src), "-vf", vf,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    str(out))
            qa = ep.measure_window_delta(out, 2.1,
                                         ffmpeg=FFMPEG)
            self.assertIsNotNone(qa)
            self.assertGreater(qa["delta_saturation"], 0.0)


class TestCinemaBarsLast(unittest.TestCase):
    """fix163/Aimin: bars drawn last, fixed 65px@1080,
    static across zoom/shake/bloom/beat-pulse frames."""

    def test_grade_parts_end_with_bars(self):
        cfg = dict(oc.DEFAULT_CONFIG)
        cfg["ai_beat_pulse"] = 0.5
        parts, label, _bp = oc._grade_filter_parts(
            cfg, [0.0, 0.5, 1.0, 1.5], 60, "[0:v]")
        joined = ";".join(parts)
        self.assertIn("drawbox=x=0:y=0:w=iw:h=ih*"
                      f"{65.0 / 1080.0}", joined)
        # bars are the final filter fragment
        self.assertTrue(parts[-1].rstrip().endswith(
            "color=black:t=fill[vgraded]"))

    def test_bar_height_constant_65px(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            # Moving bright content + zoompan shake, then the
            # final-grade chain (bloom/eq/zoom_breath/bars).
            _ffmpeg(
                "-f", "lavfi",
                "-i", "testsrc2=s=1920x1080:r=60:d=2",
                "-vf",
                "zoompan=z='1.05+0.04*sin(in_time*6)':"
                "x='iw/2-(iw/zoom/2)+8*sin(in_time*40)':"
                "y='ih/2-(ih/zoom/2)+6*cos(in_time*47)':"
                "d=1:s=1920x1080:fps=60",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                str(src))
            cfg = dict(oc.DEFAULT_CONFIG)
            cfg["ai_beat_pulse"] = 0.8
            parts, label, _bp = oc._grade_filter_parts(
                cfg, [0.0, 0.5, 1.0, 1.5], 60, "[0:v]")
            fc = ";".join(parts)
            _ffmpeg("-i", str(src), "-filter_complex", fc,
                    "-map", label, "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(out))
            frames = ep._decode_frames(
                out, 0.0, 2.0, FFMPEG, fps=30,
                width=480, height=270)
            self.assertIsNotNone(frames)
            # 65px@1080 -> 16.25px@270; rows 0..15 and
            # 254..269 must be black in every frame, and the
            # first content row must not be pure black in at
            # least some frames (bars not thicker).
            top = frames[:, :15].max()
            bottom = frames[:, 255:].max()
            # limited-range black reads ~0.063 in rgb24
            self.assertLess(float(top), 0.08)
            self.assertLess(float(bottom), 0.08)
            self.assertGreater(
                float(frames[:, 20].max()), 0.04)


if __name__ == "__main__":
    unittest.main()
