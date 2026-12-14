"""fix63 presentation-direction checks (synthetic data only).

Covers the additional janetto-style presentation change:
zoom punch retained outside the accent budget on medium/hot/
highlight shots (not quiet), stronger zoom/glow amounts, zoom
without a known BPM, stronger direction grade/accent presets,
the 0.50 cinema-bars default, and warm render-FX fog colours.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.direction import EFFECT_DEFAULTS, rules
from montage_studio.presentation import _select_accents, build_presentation
from montage_studio.production_render import effect_filter
from montage_studio.render_fx import MODEST_FX


def _shot(kill_frames=(120,), length=216):
    events = [{"id": str(i + 1), "role": "kill",
               "match_time": float(i), "source_frame": frame,
               "output_frame": frame}
              for i, frame in enumerate(kill_frames)]
    return {"shot_id": "shot-001", "source_start": 0,
            "source_end": length, "output_start": 0,
            "output_end": length, "anchor_event": events[-1]["id"],
            "anchor_output": kill_frames[-1], "events": events,
            "camera": {"scene_keyframes": []}, "grade": 0.28,
            "climax_aligned": False}


def _pres():
    return {
        "beat_motion": {"period": 0.5, "phase": 0.0,
                        "zoom": 0.045, "shake_px": 0.0},
        "audio_events": [{"time": 2.0, "stop": True,
                          "depth": 0.35, "sfx_volume": 0.0}],
        "glow": {"base": 0.05, "kill_boost": 0.085,
                 "decay_seconds": 0.8, "haze": 0.15},
    }


class ZoomOutsideBudgetTests(unittest.TestCase):
    def _select(self, tier, highlight=False):
        pres = _pres()
        row = {"index": 0, "climax_aligned": True}
        return _select_accents(
            pres, row, tier=tier, energy=0.8,
            highlight=highlight, kill_count=1)

    def test_medium_zoom_kept_outside_budget(self):
        # The music stop wins the one medium accent slot; the
        # zoom punch is base vocabulary in fix63, not dropped.
        pres = self._select("medium")
        self.assertIn("duck", pres["selection"]["chosen"])
        self.assertIn("zoom", pres["selection"]["chosen"])
        self.assertNotIn("zoom", pres["selection"]["dropped"])
        self.assertIn("beat_motion", pres)

    def test_hot_zoom_kept_outside_budget(self):
        pres = self._select("hot")
        self.assertIn("zoom", pres["selection"]["chosen"])
        self.assertIn("beat_motion", pres)

    def test_highlight_zoom_kept_even_on_quiet_tier(self):
        pres = self._select("quiet", highlight=True)
        self.assertIn("zoom", pres["selection"]["chosen"])
        self.assertIn("beat_motion", pres)

    def test_quiet_zoom_still_competes_and_can_drop(self):
        # Quiet shots are the wide contrast base: no outside-
        # budget retention, so the stop prunes the punch.
        pres = self._select("quiet")
        self.assertIn("zoom", pres["selection"]["dropped"])
        self.assertNotIn("beat_motion", pres)


class ZoomAndGlowAmountTests(unittest.TestCase):
    def test_hot_zoom_and_glow_amounts(self):
        pres = build_presentation(
            _shot(), {"tier": "hot", "energy": 0.95, "index": 1,
                      "bpm": 140.0})
        self.assertEqual(pres["beat_motion"]["zoom"], 0.05)
        self.assertEqual(pres["glow"]["kill_boost"], 0.085)

    def test_medium_zoom_amount(self):
        pres = build_presentation(
            _shot(), {"tier": "medium", "energy": 0.55,
                      "index": 1, "bpm": 140.0})
        self.assertEqual(pres["beat_motion"]["zoom"], 0.045)
        self.assertAlmostEqual(pres["glow"]["kill_boost"], 0.054,
                               places=4)

    def test_quiet_zoom_amount(self):
        pres = build_presentation(
            _shot(), {"tier": "quiet", "energy": 0.15,
                      "index": 1, "bpm": 140.0})
        self.assertEqual(pres["beat_motion"]["zoom"], 0.03)

    def test_highlight_zoom_and_glow_amounts(self):
        pres = build_presentation(
            _shot(kill_frames=(90, 150)),
            {"tier": "hot", "energy": 0.95, "index": 2,
             "bpm": 140.0, "is_final": True, "multi_kill": True})
        self.assertEqual(pres["beat_motion"]["zoom"], 0.05)
        self.assertEqual(pres["glow"]["kill_boost"], 0.11)
        self.assertIn("zoom", pres["selection"]["chosen"])

    def test_zoom_without_valid_bpm_records_neutral_period(self):
        pres = build_presentation(
            _shot(), {"tier": "medium", "energy": 0.55,
                      "index": 1, "bpm": "unknown"})
        self.assertIn("beat_motion", pres)
        self.assertEqual(pres["beat_motion"]["period"], 0.5)
        self.assertEqual(pres["beat_motion"]["zoom"], 0.045)


class DirectionAndFogTests(unittest.TestCase):
    def test_direction_preset_grade_accent_strengthened(self):
        self.assertEqual(rules(preset="clean"),
                         {"style": "clean", "grade": 0.18,
                          "accent": 0})
        self.assertEqual(rules(preset="cinematic"),
                         {"style": "cinematic", "grade": 0.55,
                          "accent": 0.45})
        self.assertEqual(rules(preset="impact"),
                         {"style": "impact", "grade": 0.65,
                          "accent": 0.80})

    def test_bars_default_is_visible_letterbox(self):
        self.assertEqual(EFFECT_DEFAULTS["bars"], 0.50)
        style = {"style": "cinematic", "grade": 0.55,
                 "accent": 0.45,
                 "effects": {"bars": EFFECT_DEFAULTS["bars"]}}
        vf = effect_filter(style, _shot(length=300))
        # Renderer: ih*0.12*k per bar; k=0.50 -> 6% top/bottom.
        self.assertIn("drawbox=x=0:y=0:w=iw:h=ih*0.060", vf)
        self.assertIn("drawbox=x=0:y=ih-ih*0.060", vf)

    def test_fog_colours_are_warm(self):
        depth = MODEST_FX["depthFogColor"]
        height = MODEST_FX["heightFogColor"]
        self.assertEqual(depth, {"r": 0.72, "g": 0.65,
                                 "b": 0.55, "a": 1.0})
        self.assertEqual(height, {"r": 0.70, "g": 0.63,
                                  "b": 0.54, "a": 1.0})
        self.assertGreater(depth["r"], depth["b"])
        self.assertGreater(height["r"], height["b"])
        # Colour only: fog intensity is unchanged.
        self.assertEqual(MODEST_FX["depthFogIntensity"], 0.08)


if __name__ == "__main__":
    unittest.main()
