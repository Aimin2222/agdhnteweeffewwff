"""fix66 effect-emphasis checks (synthetic data only).

2357 reviews + Aimin (skill effects may be emphasised more):
selective glow x2 and saturation boost x1.30 inside the fix64
raised-cosine envelope (plan values unchanged, peak-capped),
a green/yellow background-desat staircase fragment (returned
separately; the integrator splices it only when the FFmpeg
build has huesaturation), an 8-frame (0.133s) hit-stop
integrated into the landing speed ramp, and no directional
motion blur (dblur has no per-frame expression and no known
direction -- see presentation.py).
"""
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.presentation import (
    IMPACT_BACKGROUND_DESAT_STEP,
    IMPACT_BACKGROUND_DESAT_THRESHOLDS, IMPACT_GLOW_MULTIPLIER,
    IMPACT_GLOW_PEAK_CAP, IMPACT_SATURATION_MULTIPLIER,
    IMPACT_SATURATION_PEAK_CAP, LANDING_HITSTOP_FRAMES,
    build_impact, impact_envelope_value, impact_filter_chain,
    impact_filter_fragments, impact_moments, speed_breakpoints)
from montage_studio.planner import FPS


def _peak(expression):
    """Peak of a ``coef*(envelope)*mult`` fragment expression."""
    match = re.match(r"([0-9.]+)\*\(.*\)\*([0-9.]+)$", expression)
    assert match, expression
    return float(match.group(1)) * float(match.group(2))


def _slopes(points):
    return [(b[1] - a[1]) / (b[0] - a[0])
            for a, b in zip(points, points[1:])]


class GlowSaturationTests(unittest.TestCase):
    def test_glow_pulse_doubled_inside_envelope(self):
        self.assertEqual(IMPACT_GLOW_MULTIPLIER, 2.0)
        frag = impact_filter_fragments(
            build_impact("hot"), [1.0], glow_boost=0.085)
        # Plan coefficient kept, multiplier appended: peak is
        # exactly 2x the fix64 pulse, still 0 off-window
        # (envelope factor), no constant glow added.
        self.assertTrue(frag["glow_pulse"].startswith("0.0850*("))
        self.assertAlmostEqual(_peak(frag["glow_pulse"]), 0.17)
        self.assertIn(frag["envelope"], frag["glow_pulse"])

    def test_glow_peak_capped_for_old_plans(self):
        frag = impact_filter_fragments(
            build_impact("hot", highlight=True), [1.0],
            glow_boost=0.25)  # validation ceiling
        self.assertAlmostEqual(_peak(frag["glow_pulse"]),
                               IMPACT_GLOW_PEAK_CAP)

    def test_saturation_boost_scaled_and_capped(self):
        self.assertEqual(IMPACT_SATURATION_MULTIPLIER, 1.30)
        expected_peak = {"quiet": 0.208, "medium": 0.338,
                         "hot": 0.442}
        for tier, peak in expected_peak.items():
            impact = build_impact(tier)
            frag = impact_filter_fragments(impact, [1.0])
            match = re.search(
                r"saturation='1\+([0-9.]+)\*\(.*\)\*([0-9.]+)'",
                frag["eq"])
            self.assertIsNotNone(match, frag["eq"])
            # Recorded plan boost is the coefficient (contract
            # unchanged); effective peak is boost x1.30, so
            # medium and up clear +30% momentary saturation.
            self.assertAlmostEqual(float(match.group(1)),
                                   impact["saturation_boost"])
            self.assertAlmostEqual(
                float(match.group(1)) * float(match.group(2)),
                peak, places=3)
        highlight = impact_filter_fragments(
            build_impact("hot", highlight=True), [1.0])
        match = re.search(
            r"saturation='1\+([0-9.]+)\*\(.*\)\*([0-9.]+)'",
            highlight["eq"])
        self.assertAlmostEqual(
            float(match.group(1)) * float(match.group(2)),
            IMPACT_SATURATION_PEAK_CAP, places=3)

    def test_plan_values_unchanged(self):
        # Old plans render stronger via the fragment
        # multipliers; the recorded boosts do not move.
        self.assertEqual(build_impact("hot")["saturation_boost"],
                         0.34)
        self.assertEqual(
            build_impact("hot", highlight=True)
            ["saturation_boost"], 0.40)

    def test_no_directional_motion_blur_anywhere(self):
        frag = impact_filter_fragments(
            build_impact("hot", aa_intervals=[(0.4, 0.7)],
                         duration_seconds=3.6),
            [2.0], glow_boost=0.085)
        joined = ",".join(frag.values())
        for banned in ("dblur", "tblend", "tmix", "gblur",
                       "boxblur"):
            self.assertNotIn(banned, joined)


class BackgroundDesatTests(unittest.TestCase):
    def test_staircase_structure_and_windows(self):
        frag = impact_filter_fragments(build_impact("hot"), [1.0])
        steps = frag["background"].split(",huesaturation=")
        self.assertEqual(len(steps),
                         len(IMPACT_BACKGROUND_DESAT_THRESHOLDS))
        for step in steps:
            self.assertIn("colors=g+y", step)
            self.assertIn(
                f"saturation={IMPACT_BACKGROUND_DESAT_STEP:.4f}",
                step)
        # Windows nest inside the envelope window (1.0+-0.32)
        # and shrink as the threshold rises.
        windows = [(float(a), float(b)) for a, b in re.findall(
            r"between\(t,([0-9.]+),([0-9.]+)\)",
            frag["background"])]
        self.assertEqual(len(windows), 4)
        for start, end in windows:
            self.assertTrue(0.68 <= start < 1.0 < end <= 1.32)
        widths = [end - start for start, end in windows]
        self.assertEqual(widths, sorted(widths, reverse=True))

    def test_aa_moment_reaches_only_lower_steps(self):
        # AA weight 0.75 < 0.8 threshold: the top step's gate
        # covers the kill window only, never the AA window.
        frag = impact_filter_fragments(
            build_impact("hot", aa_intervals=[(0.4, 0.7)],
                         duration_seconds=3.6), [2.0])
        top_step = frag["background"].rsplit(
            ",huesaturation=", 1)[-1]
        self.assertEqual(top_step.count("between("), 1)
        self.assertIn("between(t,1.9055,2.0945)", top_step)

    def test_background_not_in_standalone_chain(self):
        # Availability contract: huesaturation may be absent
        # from older FFmpeg, so the chain that callers splice
        # unconditionally must not carry it; production_render
        # splices fragments["background"] under its existing
        # _ffmpeg_has_filter guard.
        chain = impact_filter_chain(build_impact("hot"), [1.0])
        self.assertNotIn("huesaturation", chain)
        empty = impact_filter_fragments(build_impact("hot"), [])
        self.assertEqual(empty["background"], "")


class HitstopTests(unittest.TestCase):
    def test_hitstop_duration_in_review_range(self):
        seconds = LANDING_HITSTOP_FRAMES / FPS
        self.assertTrue(0.10 <= seconds <= 0.15, seconds)

    def test_hitstop_segment_shape(self):
        for n_frames, kill, kwargs in (
                (360, 240, {}),
                (510, 240, {"min_speed": 0.30}),
                (360, 240, {"min_speed": 0.55}),
                (390, 300, {"min_speed": 0.45,
                            "neighbour_kill_gap_seconds": 1.5})):
            points = speed_breakpoints(n_frames, kill, 1.0,
                                       **kwargs)
            self.assertIsNotNone(points, (n_frames, kill, kwargs))
            self.assertEqual(points[0], [0, 0])
            self.assertEqual(points[-1], [n_frames, n_frames])
            self.assertIn([kill, kill], points)
            index = points.index([kill, kill])
            out_len = points[index + 1][0] - kill
            src_len = points[index + 1][1] - kill
            # One unsplit 8-frame segment advancing 2-4 source
            # frames: near-stop, never a freeze/replay.
            self.assertEqual(out_len, LANDING_HITSTOP_FRAMES)
            self.assertTrue(2 <= src_len <= 4, points[index:index + 2])
            self.assertTrue(0.25 <= src_len / out_len <= 0.50)
            # No breakpoint inside the hit-stop.
            self.assertFalse(any(
                kill < p[0] < kill + LANDING_HITSTOP_FRAMES
                for p in points))
            # Monotonic, no slope is a freeze, compensation
            # stays bounded (no burst to repay the hit-stop).
            slopes = _slopes(points)
            self.assertTrue(all(s >= 0.20 for s in slopes), slopes)
            # 1.667 is the pre-existing integer quantisation of
            # the compensation plateau on the short-tail case.
            self.assertLessEqual(max(slopes), 1.70, slopes)

    def test_recovery_after_hitstop(self):
        points = speed_breakpoints(510, 240, 1.0, min_speed=0.30)
        slopes = _slopes(points)
        index = points.index([240, 240])
        # Approach already slow, hit-stop deepest, then the
        # afterglow rise is under way by kill+0.2s.
        self.assertLessEqual(slopes[index - 1], 0.50)
        self.assertLessEqual(slopes[index], 0.35)
        # The 4-frame segment right after the hit-stop may
        # quantise to the same slope; recovery is clear by the
        # following segment (kill+0.2s region).
        self.assertLessEqual(slopes[index], slopes[index + 1])
        self.assertLess(slopes[index], slopes[index + 2])
        self.assertTrue(0.35 <= slopes[index + 2] <= 0.75)


def _ffmpeg_has_huesaturation():
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                         capture_output=True, timeout=60)
    return b" huesaturation " in out.stdout


@unittest.skipUnless(shutil.which("ffmpeg"),
                     "ffmpeg not available")
class FfmpegSyntheticTests(unittest.TestCase):
    W, H, FPS_N, DUR = 160, 90, 60, 2.0

    def _frames(self, color, vf):
        cmd = ["ffmpeg", "-v", "error", "-f", "lavfi",
               "-i", f"color=c={color}:s={self.W}x{self.H}"
                     f":d={self.DUR}:r={self.FPS_N}",
               "-vf", vf + ",format=rgb24",
               "-f", "rawvideo", "-"]
        out = subprocess.run(cmd, capture_output=True, timeout=120)
        self.assertEqual(out.returncode, 0,
                         out.stderr.decode("utf-8", "replace"))
        size = self.W * self.H * 3
        return [out.stdout[i:i + size]
                for i in range(0, len(out.stdout), size)]

    @staticmethod
    def _saturation(frame):
        red, green, blue = frame[:3]
        peak = max(red, green, blue)
        return 0.0 if peak == 0 else (peak - min(red, green,
                                                 blue)) / peak

    def test_glow_pulse_peak_is_double(self):
        frag = impact_filter_fragments(
            build_impact("hot"), [1.0], glow_boost=0.085)
        env = frag["envelope"]
        single = self._frames(
            "0x808080", f"eq=brightness='0.0850*({env})':eval=frame")
        double = self._frames(
            "0x808080",
            f"eq=brightness='{frag['glow_pulse']}':eval=frame")
        # Off-window identical (no constant glow), peak delta
        # roughly doubles (eq brightness is not perfectly
        # linear in rgb24, hence the band).
        self.assertEqual(single[0][0], double[0][0])
        ratio = ((double[60][0] - double[0][0])
                 / (single[60][0] - single[0][0]))
        self.assertTrue(1.8 <= ratio <= 2.4, ratio)

    @unittest.skipUnless(_ffmpeg_has_huesaturation(),
                         "huesaturation not available")
    def test_background_desat_selective_and_momentary(self):
        frag = impact_filter_fragments(build_impact("hot"), [1.0])
        for color, selective in (("0x2a7a2a", True),   # terrain
                                 ("0x7a2a2a", False)):  # subject
            eq_only = self._frames(color, frag["eq"])
            with_bg = self._frames(
                color, frag["eq"] + "," + frag["background"])
            # Momentary: off-window frames identical.
            self.assertAlmostEqual(self._saturation(eq_only[0]),
                                   self._saturation(with_bg[0]),
                                   places=3)
            if selective:
                # Peak: background desat pulls green well below
                # the eq-only peak, still above baseline.
                self.assertLess(self._saturation(with_bg[60]),
                                self._saturation(eq_only[60]) - 0.04)
                self.assertGreater(self._saturation(with_bg[60]),
                                   self._saturation(with_bg[0]))
            else:
                # Red subject hues are not desaturated.
                self.assertAlmostEqual(
                    self._saturation(eq_only[60]),
                    self._saturation(with_bg[60]), places=3)
            # No hard step: largest per-frame saturation change
            # across the whole hill stays small.
            values = [self._saturation(f) for f in with_bg]
            steps = [abs(b - a)
                     for a, b in zip(values, values[1:])]
            self.assertLess(max(steps), 0.04)

    def test_envelope_still_smooth(self):
        moments = impact_moments(build_impact("hot"), [1.0])
        values = [impact_envelope_value(moments, i / 60.0)
                  for i in range(120)]
        steps = [abs(b - a) for a, b in zip(values, values[1:])]
        self.assertLess(max(steps), 0.09)
        self.assertAlmostEqual(values[60], 1.0, places=9)
        self.assertAlmostEqual(values[0], 0.0, places=9)


if __name__ == "__main__":
    unittest.main()
