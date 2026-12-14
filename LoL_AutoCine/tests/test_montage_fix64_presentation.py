"""fix64 impact-envelope checks (synthetic data only).

Covers the flashy kill/AA-moment boost: one raised-cosine hill
drives saturation/contrast/brightness/glow/zoom/vignette only
around the moment (no hard ON/OFF, no constant grade change),
AA intervals are an optional planner input (default None), the
plan record validates, and the generated FFmpeg fragments run
on a short synthetic clip with the expected peak/off-peak
behaviour measured on real frames.
"""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.planner import PlanError
from montage_studio.presentation import (
    IMPACT_AA_WEIGHT, UNIFIED_GRADE, build_impact, build_presentation,
    impact_envelope_expression, impact_envelope_value,
    impact_filter_chain, impact_filter_fragments, impact_moments,
    normalize_aa_intervals, validate_presentation)


def _shot(kill_frames=(120,), length=216, **extra):
    events = [{"id": str(i + 1), "role": "kill",
               "match_time": float(i), "source_frame": frame,
               "output_frame": frame}
              for i, frame in enumerate(kill_frames)]
    shot = {"shot_id": "shot-001", "source_start": 0,
            "source_end": length, "output_start": 0,
            "output_end": length,
            "anchor_event": events[-1]["id"] if events else None,
            "anchor_output": kill_frames[-1] if kill_frames
            else length // 2,
            "events": events,
            "camera": {"scene_keyframes": []}, "grade": 0.28,
            "climax_aligned": False}
    shot.update(extra)
    return shot


class EnvelopeShapeTests(unittest.TestCase):
    def setUp(self):
        self.impact = build_impact("hot")
        self.moments = impact_moments(self.impact, [2.0])

    def test_hill_is_zero_at_edges_and_one_at_centre(self):
        half = self.impact["half_width_seconds"]
        self.assertTrue(0.2 <= half <= 0.4)
        for t in (2.0 - half - 0.5, 2.0 - half, 2.0 + half,
                  2.0 + half + 0.5):
            self.assertAlmostEqual(
                impact_envelope_value(self.moments, t), 0.0,
                places=9)
        self.assertAlmostEqual(
            impact_envelope_value(self.moments, 2.0), 1.0, places=9)

    def test_no_hard_step_anywhere_at_60fps(self):
        # The anti-flicker contract: consecutive frames never jump.
        values = [impact_envelope_value(self.moments, i / 60.0)
                  for i in range(240)]
        steps = [abs(b - a) for a, b in zip(values, values[1:])]
        self.assertLess(max(steps), 0.09)
        # Edge approach is gentler than the mid-slope (zero
        # derivative at the window edges, unlike a gated pulse).
        half = self.impact["half_width_seconds"]
        edge_step = impact_envelope_value(
            self.moments, 2.0 - half + 1 / 60.0)
        self.assertLess(edge_step, 0.01)

    def test_overlapping_moments_take_max_not_sum(self):
        impact = build_impact("hot", aa_intervals=[(1.9, 2.1)],
                              duration_seconds=3.6)
        moments = impact_moments(impact, [2.0])
        peak = max(impact_envelope_value(moments, i / 240.0)
                   for i in range(720))
        self.assertLessEqual(peak, 1.0)
        self.assertAlmostEqual(
            impact_envelope_value(moments, 2.0), 1.0, places=9)

    def test_aa_moment_peaks_at_reduced_weight(self):
        impact = build_impact("medium", aa_intervals=[(0.4, 0.7)],
                              duration_seconds=3.6)
        moments = impact_moments(impact, [])
        self.assertEqual(len(moments), 1)
        centre, half, weight = moments[0]
        self.assertAlmostEqual(centre, 0.55)
        self.assertTrue(0.24 <= half <= 0.45)
        self.assertEqual(weight, IMPACT_AA_WEIGHT)
        self.assertAlmostEqual(
            impact_envelope_value(moments, centre),
            IMPACT_AA_WEIGHT, places=9)

    def test_expression_is_smooth_hill_not_enable_gate(self):
        expr = impact_envelope_expression(self.moments)
        self.assertIn("cos(PI*clip((t-2.0000)/0.3200,-1,1))", expr)
        self.assertNotIn("between", expr)
        self.assertNotIn("gte", expr)
        self.assertEqual(impact_envelope_expression([]), "0")


class ImpactPlanTests(unittest.TestCase):
    def test_tier_table_zoom_and_width_bounds(self):
        for tier, zoom in (("quiet", 0.030), ("medium", 0.045),
                           ("hot", 0.055)):
            impact = build_impact(tier)
            self.assertEqual(impact["zoom"], zoom)
            self.assertTrue(1.03 <= 1 + impact["zoom"] <= 1.06)
            self.assertTrue(
                0.2 <= impact["half_width_seconds"] <= 0.4)
            self.assertEqual(impact["aa_moments"], [])
        highlight = build_impact("hot", highlight=True)
        self.assertEqual(highlight["zoom"], 0.060)
        self.assertGreater(highlight["saturation_boost"],
                           build_impact("hot")["saturation_boost"])

    def test_build_presentation_records_impact_and_keeps_grade(self):
        pres = build_presentation(
            _shot(), {"tier": "hot", "energy": 0.95, "index": 1,
                      "bpm": 140.0})
        self.assertIn("impact", pres)
        self.assertEqual(pres["impact"]["zoom"], 0.055)
        # Constant grade untouched: flash is peak-relative only.
        self.assertEqual(pres["grade"]["saturation"],
                         UNIFIED_GRADE["saturation"])
        self.assertEqual(pres["grade"]["contrast"],
                         UNIFIED_GRADE["contrast"])
        # Round-trips through validation (style/cache contract).
        self.assertEqual(validate_presentation(pres), pres)

    def test_no_kill_no_aa_no_impact(self):
        pres = build_presentation(
            _shot(kill_frames=()),
            {"tier": "medium", "energy": 0.5, "index": 0,
             "bpm": 120.0})
        self.assertNotIn("impact", pres)

    def test_aa_argument_and_shot_key_routes(self):
        row = {"tier": "medium", "energy": 0.55, "index": 1,
               "bpm": 140.0}
        via_arg = build_presentation(
            _shot(), row, aa_intervals=[{"start_seconds": 0.4,
                                         "end_seconds": 0.7}])
        self.assertEqual(via_arg["impact"]["aa_moments"],
                         [[0.55, 0.31]])
        via_shot = build_presentation(
            _shot(aa_intervals=[(0.4, 0.7)]), row)
        self.assertEqual(via_shot["impact"]["aa_moments"],
                         [[0.55, 0.31]])
        # Explicit argument wins over the shot key; explicit
        # empty list disables AA hills.
        explicit = build_presentation(
            _shot(aa_intervals=[(0.4, 0.7)]), row, aa_intervals=[])
        self.assertEqual(explicit["impact"]["aa_moments"], [])
        # Default None + no shot key: unchanged, no AA hills.
        default = build_presentation(_shot(), row)
        self.assertEqual(default["impact"]["aa_moments"], [])

    def test_aa_outside_shot_dropped_malformed_rejected(self):
        self.assertEqual(
            normalize_aa_intervals([(10.0, 10.3)],
                                   duration_seconds=3.6), [])
        for bad in ([(0.7, 0.4)], [("x", 1.0)], [(0.1,)],
                    [{"start": 0.1}], [(0.0, float("inf"))],
                    [(i * 0.1, i * 0.1 + 0.05) for i in range(33)]):
            with self.assertRaises(PlanError):
                normalize_aa_intervals(bad, duration_seconds=3.6)

    def test_old_plan_without_impact_still_validates(self):
        old = {"tier": "hot", "energy": 0.9, "factor": 1.0,
               "glow": {"base": 0.05, "kill_boost": 0.085,
                        "decay_seconds": 0.8, "haze": 0.15}}
        self.assertEqual(validate_presentation(old), old)
        bad = dict(old, impact={"saturation_boost": 2.0})
        with self.assertRaises(PlanError):
            validate_presentation(bad)


class FragmentTests(unittest.TestCase):
    def setUp(self):
        self.impact = build_impact("hot", aa_intervals=[(0.4, 0.7)],
                                   duration_seconds=3.6)
        self.fragments = impact_filter_fragments(
            self.impact, [2.0], size=(320, 180), glow_boost=0.085)

    def test_fragments_carry_one_shared_envelope(self):
        env = self.fragments["envelope"]
        self.assertIn("max(", env)  # kill hill + AA hill
        for key in ("eq", "zoom", "vignette", "glow_pulse"):
            self.assertIn(env, self.fragments[key], key)
        self.assertIn("saturation='1+0.3400*(", self.fragments["eq"])
        self.assertIn("contrast='1+0.0850*(", self.fragments["eq"])
        self.assertIn("eval=frame", self.fragments["eq"])
        self.assertIn("scale=w='320*(1+0.0550*(",
                      self.fragments["zoom"])
        self.assertIn("crop=320:180", self.fragments["zoom"])
        self.assertIn("vignette=angle='0.2600*(",
                      self.fragments["vignette"])
        self.assertTrue(
            self.fragments["glow_pulse"].startswith("0.0850*("))

    def test_gate_windows_cover_only_the_hills(self):
        # eq/vignette are identity at the gate edges (env=0), so
        # the enable toggle there is not a visual step.
        self.assertIn("enable='between(t,0.2400,0.8600)"
                      "+between(t,1.6800,2.3200)'",
                      self.fragments["eq"])

    def test_no_moments_no_fragments(self):
        empty = impact_filter_fragments(build_impact("hot"), [])
        self.assertEqual(empty["envelope"], "0")
        self.assertEqual(impact_filter_chain(build_impact("hot"), []),
                         "")
        self.assertEqual(impact_filter_chain(None, [1.0]), "")

    def test_chain_joins_eq_zoom_vignette(self):
        chain = impact_filter_chain(self.impact, [2.0],
                                    size=(320, 180))
        self.assertTrue(chain.startswith("eq="))
        self.assertIn(",scale=", chain)
        self.assertIn(",vignette=", chain)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not available")
class FfmpegSyntheticTests(unittest.TestCase):
    """Apply the fragments to short synthetic clips, measure frames."""

    W, H, FPS, DUR = 320, 180, 60, 2.0

    def _frames(self, source, vf):
        cmd = ["ffmpeg", "-v", "error", "-f", "lavfi",
               "-i", source, "-vf", vf + ",format=rgb24",
               "-f", "rawvideo", "-"]
        out = subprocess.run(cmd, capture_output=True, timeout=120)
        self.assertEqual(out.returncode, 0,
                         out.stderr.decode("utf-8", "replace"))
        size = self.W * self.H * 3
        self.assertEqual(len(out.stdout) % size, 0)
        return [out.stdout[i:i + size]
                for i in range(0, len(out.stdout), size)]

    def test_full_chain_runs_and_keeps_frame_size(self):
        impact = build_impact("highlight", aa_intervals=[(0.3, 0.55)],
                              duration_seconds=self.DUR)
        chain = impact_filter_chain(impact, [1.0],
                                    size=(self.W, self.H))
        frames = self._frames(
            f"testsrc2=s={self.W}x{self.H}:d={self.DUR}:r={self.FPS}",
            chain)
        self.assertEqual(len(frames), int(self.DUR * self.FPS))

    def test_saturation_and_contrast_peak_only_at_moment(self):
        impact = build_impact("hot")
        eq = impact_filter_fragments(impact, [1.0])["eq"]
        frames = self._frames(
            f"color=c=0x7a4a28:s={self.W}x{self.H}"
            f":d={self.DUR}:r={self.FPS}", eq)

        def spread(frame):
            centre = (self.H // 2 * self.W + self.W // 2) * 3
            rgb = frame[centre:centre + 3]
            return max(rgb) - min(rgb), rgb

        off_spread, off_rgb = spread(frames[6])       # t=0.1s
        peak_spread, _ = spread(frames[60])           # t=1.0s
        after_spread, after_rgb = spread(frames[114])  # t=1.9s
        self.assertGreater(peak_spread, off_spread + 8)
        # Off-window frames are the untouched source colour.
        self.assertEqual(off_rgb, after_rgb)
        self.assertEqual(off_spread, after_spread)

    def test_vignette_darkens_corners_only_at_peak(self):
        impact = build_impact("hot")
        vignette = impact_filter_fragments(impact, [1.0])["vignette"]
        frames = self._frames(
            f"color=white:s={self.W}x{self.H}"
            f":d={self.DUR}:r={self.FPS}", vignette)

        def corner_centre(frame):
            corner = frame[(2 * self.W + 2) * 3]
            centre = frame[(self.H // 2 * self.W + self.W // 2) * 3]
            return corner, centre

        off_corner, off_centre = corner_centre(frames[6])
        peak_corner, peak_centre = corner_centre(frames[60])
        self.assertEqual(off_corner, 255)
        self.assertLess(peak_corner, 240)  # measured ~0.87*255
        self.assertEqual(off_centre, peak_centre)


if __name__ == "__main__":
    unittest.main()
