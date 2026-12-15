"""fix76: 4s kill lead-in, cinema every shot, flashier impact."""
import os
import unittest
from unittest import mock

from montage_studio import auto_director, planner, presentation
from montage_studio.production_render import effect_filter


def _shot(start=600):
    return {"shot_id": "shot-003", "output_start": start,
            "output_end": start + 330, "anchor_output": start + 240,
            "events": [{"role": "kill"}]}


class Fix76(unittest.TestCase):
    def test_lead_in_four_seconds(self):
        self.assertEqual(planner.STANDARD_PRE_SECONDS, 4.0)
        self.assertEqual(planner.Preferences().pre, 4.0)
        self.assertEqual(
            auto_director.AUTO_DIRECTOR_DEFAULTS["lead_in_sec"], 4.0)
        start, end = planner.calculate_shot_interval(100.0)
        self.assertEqual((start, end), (96.0, 101.5))

    def test_longer_shots_fewer_better_kills(self):
        self.assertGreaterEqual(
            planner.target_shot_seconds(["kill"], 0.5, 0), 5.5)
        group = [planner.Impact("e1", 100.0, 6000, "kill")]
        self.assertGreaterEqual(
            planner.estimate_group_seconds(
                group, planner.Preferences()), 5.4)

    def test_cinema_bars_every_landscape_shot(self):
        style = {"style": "clean", "grade": 0.3, "accent": 0.0}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MONTAGE_CINEMA_BARS", None)
            vf = effect_filter(style, _shot())  # not opening shot
        self.assertEqual(vf.count("drawbox"), 2)
        # Vertical keeps no bars.
        vf_v = effect_filter(style, _shot(), size=(1080, 1920))
        self.assertNotIn("drawbox", vf_v)

    def test_flashier_base_and_impact(self):
        style = {"style": "clean", "grade": 0.3, "accent": 0.0}
        vf = effect_filter(style, _shot())
        self.assertIn("saturation=1.16", vf)  # LUT auto path
        hot = presentation.IMPACT_BOOSTS["hot"]
        self.assertGreaterEqual(hot["saturation_boost"], 0.44)
        self.assertGreaterEqual(hot["zoom"], 0.09)
        impact = presentation.build_impact("hot")
        self.assertGreater(impact["zoom"], 0.06)  # old clamp gone
        frag = presentation.impact_filter_fragments(impact, [4.0])
        self.assertIn("rgbashift", frag["chroma"])
        self.assertIn("vignette", frag["vignette"])

    def test_no_kill_text(self):
        self.assertFalse(auto_director.AUTO_DIRECTOR_FORCED["callout"])


if __name__ == "__main__":
    unittest.main()
