"""fix31: unified grade, one punctuation, glow, 6% callout,
fade-only transitions, smooth speed hill (lolnam/janetto rebuild).
Synthetic data only."""
import unittest

from montage_studio.auto_judgment import _shot_effects
from montage_studio.desktop import EFFECT_PRESETS
from montage_studio.presentation import (
    TRANSITION_CYCLE, UNIFIED_GRADE, build_presentation,
    speed_breakpoints, validate_presentation)
from montage_studio.production_render import (
    _effect_filters, ass_callout_document, effect_filter)

SHOT = {"output_start": 0, "output_end": 360, "anchor_output": 240,
        "shot_id": "shot-001",
        "events": [{"role": "kill", "output_frame": 240}]}


def _pres(tier="hot", index=0, **row):
    base = {"tier": tier, "energy": 0.9, "index": index,
            "is_final": False, "climax_aligned": False, "bpm": 128}
    base.update(row)
    return build_presentation(SHOT, base, ())


class UnifiedGradeTests(unittest.TestCase):
    def test_grade_identical_every_scene(self):
        grades = [_pres(index=i)["grade"] for i in range(4)]
        self.assertTrue(all(g == grades[0] for g in grades))
        self.assertEqual(grades[0]["saturation"], 0.84)  # fix56
        self.assertEqual(grades[0]["hue"], 0.0)
        self.assertGreater(grades[0]["balance"][0], 0)   # warm
        self.assertLess(grades[0]["balance"][2], 0)

    def test_base_chain_desaturates_and_lifts_blacks(self):
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0},
            SHOT, size=(640, 360))
        self.assertIn("saturation=0.84", vf)  # fix56 global sat down
        self.assertIn("curves=all='0/0.045", vf)  # lifted shadow floor
        self.assertIn("colorbalance=rs=0.03:gs=-0.01:bs=-0.04:rm=0.10", vf)
        # fix56 background green/yellow desaturated, subject hues lifted
        self.assertIn("huesaturation=colors=g+y", vf)
        self.assertIn("huesaturation=colors=r+m:saturation=0.15", vf)
        self.assertNotIn("hue=", vf)
        self.assertNotIn("vignette=angle=0.30", vf)

    def test_old_plan_hue_and_saturation_neutralised(self):
        out = validate_presentation({"grade": {
            "name": "teal", "hue": -12.0, "saturation": 1.0,
            "contrast": 1.06, "balance": [-0.05, 0.03, 0.04]}})
        self.assertEqual(out["grade"]["hue"], 0.0)


class OnePunctuationTests(unittest.TestCase):
    def test_auto_effects_single_punctuation(self):
        for tier in ("quiet", "medium", "hot"):
            for index in range(6):
                effects = _shot_effects(tier, 0.9, index, True, True)
                self.assertLessEqual(len(effects), 1, (tier, index))
                for banned in ("glitch", "vignette_fx", "zoom_blur",
                               "radial_blur", "motion_camera", "grain"):
                    self.assertNotIn(banned, effects)

    def test_presets_rebuilt(self):
        self.assertEqual(EFFECT_PRESETS["キル強調"], {"flash": 0.15})
        self.assertNotIn("vignette_fx", EFFECT_PRESETS["シネマ強め"])
        self.assertNotIn("grain", EFFECT_PRESETS["シネマ強め"])

    def test_render_arbitration_and_caps(self):
        filters = _effect_filters(
            {"flash": 0.55, "chroma_leak": 0.35, "glitch": 0.3,
             "zoom_blur": 0.25}, SHOT, (1920, 1080))
        joined = ",".join(filters)
        # Exactly one punctuation family survives.
        families = [name for name in ("rgbashift", "noise", "tmix")
                    if name in joined]
        self.assertLessEqual(len(families), 1)
        # Flash amplitude capped at 0.12, window kill+0.10..+0.45.
        flash = _effect_filters({"flash": 0.55}, SHOT, (1920, 1080))
        self.assertIn("0.120*exp(-25*", flash[0])
        self.assertIn("between(t,4.100,4.450)", flash[0])
        # Chroma capped at 3px at 1080p.
        chroma = _effect_filters({"chroma_leak": 0.35}, SHOT,
                                 (1920, 1080))
        self.assertIn("rgbashift=rh=3:bh=-3", chroma[0])
        # Zoom punch has no tmix ghosting.
        zoom = _effect_filters({"zoom_blur": 0.25}, SHOT, (1920, 1080))
        self.assertNotIn("tmix", zoom[0])


class GlowCalloutTransitionTests(unittest.TestCase):
    def test_glow_rendered_haze_cut_fix46(self):
        pres = _pres()
        self.assertEqual(pres["glow"]["base"], 0.05)
        self.assertEqual(pres["glow"]["haze"], 0.15)
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0,
             "presentation": pres}, SHOT, size=(640, 360))
        self.assertIn("blend=all_mode=screen:all_opacity=0.0500", vf)
        self.assertIn("curves=all='0/0 0.6/0 1/1'", vf)
        self.assertIn("vignette=angle=0.407:mode=backward", vf)  # fix56 stronger corner lift
        self.assertIn("format=gbrp", vf)

    def test_callout_bottom_centre_no_pop_fix56(self):
        doc = ass_callout_document("KILL", SHOT, (1920, 1080), scale=1.0)
        self.assertIn(",73,", doc)               # fix56: 6.8% of 1080, a step smaller
        self.assertIn("\\an2\\pos(960,1026)", doc)  # bottom-centre
        self.assertIn("\\fad(250,300)", doc)
        self.assertNotIn("fscx", doc)
        self.assertNotIn("move(", doc)

    def test_transitions_fade_family_only(self):
        # fix61: xfade fade goes through black; dissolve only.
        self.assertEqual(TRANSITION_CYCLE, ("dissolve",))
        for index in range(6):
            self.assertIn(_pres(index=index)["transition"]["name"],
                          TRANSITION_CYCLE)
        out = validate_presentation(
            {"transition": {"name": "circleopen", "duration": 0.3}})
        self.assertEqual(out["transition"]["name"], "dissolve")

    def test_beat_motion_section_only_no_shake(self):
        # fix63: a hot shot keeps the zoom punch outside the
        # accent budget even when slow wins the main slot.
        hot = _pres()
        self.assertIn("beat_motion", hot)
        self.assertEqual(hot["beat_motion"]["zoom"], 0.05)
        self.assertEqual(hot["beat_motion"]["shake_px"], 0.0)
        self.assertEqual(hot["glow"]["kill_boost"], 0.085)
        # At a climax slow still wins the main accent slot;
        # glow boost (fix54) and zoom punch (fix63) are kept
        # outside it.  fix59: kill callout abolished.
        pres = _pres(climax_aligned=True)
        self.assertIn("beat_motion", pres)
        self.assertNotIn("zoom", pres["selection"]["dropped"])
        self.assertEqual(pres["selection"]["chosen"],
                         ["slow", "glow_boost", "zoom"])
        out = validate_presentation({"beat_motion": {
            "period": 0.5, "phase": 0.1, "zoom": 0.035,
            "shake_px": 5.0}})
        self.assertEqual(out["beat_motion"]["shake_px"], 0.0)
        self.assertEqual(out["beat_motion"]["zoom"], 0.035)  # fix50 push-in cap


class SpeedHillTests(unittest.TestCase):
    def test_smooth_single_hill(self):
        points = speed_breakpoints(360, 240, 1.0)
        self.assertEqual(points[0], [0, 0])
        self.assertEqual(points[-1], [360, 360])
        self.assertIn([240, 240], points)
        slopes = [(b[1] - a[1]) / (b[0] - a[0])
                  for a, b in zip(points, points[1:])]
        # fix56 landing: 2-3 frame hit-stop quantises to a
        # ~0.22-0.33x segment at impact, never a freeze/replay
        # (slope stays >0), compensation bounded at 1.6x.
        self.assertTrue(all(0.20 <= s <= 1.6 for s in slopes), slopes)
        self.assertAlmostEqual(min(slopes), 0.22, delta=0.05)
        kill_index = points.index([240, 240])
        self.assertLess(slopes[kill_index - 1], 0.9)
        self.assertLess(slopes[kill_index], 0.9)


if __name__ == "__main__":
    unittest.main()
