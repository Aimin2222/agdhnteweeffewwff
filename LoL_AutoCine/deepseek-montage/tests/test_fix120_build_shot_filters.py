"""fix120: _build_shot_filters _ke NameError regression.

fix119 added kill-effect branches referencing _ke in
_build_shot_filters (render_3d replayonly path) without
defining it; any shot through that path raised NameError.
monochrome_flash / color_invert / light_streak also had no
implementation there (silently no-op).  These tests call the
function for every kill_effect value.
"""
import unittest

from montage_studio.one_click import (
    DEFAULT_CONFIG, _build_shot_filters)

ALL_EFFECTS = [
    "flash", "ca_pulse", "bloom_burst", "zoom_punch",
    "lens_barrel", "lens_pincushion", "edge_pop",
    "monochrome_flash", "color_invert", "light_streak",
    "afterimage", "radial_blur", "perspective_tilt",
    "rotate_tilt", "none", None,
]


def _cfg(**over):
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(over)
    return cfg


def _shot(effect, **over):
    shot = {"shot_id": "shot-001", "ai_kill_effect": effect,
            "ai_shake": 0.5, "ai_flash_brightness": 0.1}
    shot.update(over)
    return shot


class BuildShotFiltersTests(unittest.TestCase):
    def test_all_kill_effects_do_not_raise(self):
        for effect in ALL_EFFECTS:
            with self.subTest(effect=effect):
                filters = _build_shot_filters(
                    _shot(effect), _cfg(), 2.0, 60)
                self.assertTrue(filters)
                joined = ",".join(filters)
                self.assertIn("format=yuv420p", joined)

    def test_new_effects_actually_render(self):
        mono = ",".join(_build_shot_filters(
            _shot("monochrome_flash"), _cfg(), 2.0, 60))
        self.assertIn("saturation=", mono)
        self.assertIn("exp(-pow(", mono)  # gaussian envelope

        inv = ",".join(_build_shot_filters(
            _shot("color_invert"), _cfg(), 2.0, 60))
        self.assertIn("negate", inv)
        self.assertIn("overlay", inv)
        self.assertIn("d=0.12", inv)  # >=100ms alpha fade

        streak = ",".join(_build_shot_filters(
            _shot("light_streak", ai_bloom_opacity=0.2),
            _cfg(), 2.0, 60))
        self.assertIn("gblur=sigma=2:sigmaV=15", streak)
        self.assertIn("blend=all_mode=screen", streak)

    def test_ai_required_rejects_invalid_effect(self):
        with self.assertRaises(RuntimeError):
            _build_shot_filters(
                _shot("bogus"), _cfg(ai_required=True), 2.0, 60)
        with self.assertRaises(RuntimeError):
            _build_shot_filters(
                _shot(None), _cfg(ai_required=True), 2.0, 60)

    def test_skillshot_variant(self):
        filters = _build_shot_filters(
            _shot("edge_pop", skillshot=True,
                  ai_saturation=1.2, ai_contrast=1.1),
            _cfg(), 2.0, 60)
        self.assertIn("unsharp", ",".join(filters))


if __name__ == "__main__":
    unittest.main()
