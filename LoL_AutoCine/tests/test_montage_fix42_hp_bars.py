"""fix42: HP bars are category-only in the Replay API.

No per-champion/ally/enemy flag exists (LeagueDirector field names
and the Lolnam Editor render schema agree: healthBarChampions /
Structures / Wards / Pets / Minions only), so the app offers all
champions or none, default none (fix43), restored after filming.
"""
import unittest

from montage_studio import hud
from montage_studio.desktop import project_from_fields


class FakeApi:
    def __init__(self):
        self.state = {k: True for k in hud.ALL_FLAGS}
        self.writes = []

    def render(self):
        return dict(self.state)

    def set_render(self, **vals):
        self.writes.append(dict(vals))
        self.state.update(vals)


class HpBarModeTests(unittest.TestCase):
    def test_no_per_champion_flag_exists(self):
        self.assertEqual(
            hud.BAR_FLAGS,
            ["healthBarChampions", "healthBarStructures",
             "healthBarWards", "healthBarPets", "healthBarMinions"])

    def test_all_champions_mode(self):
        vals = hud.hide_values(keep_champion_bars=True)
        self.assertTrue(vals["healthBarChampions"])
        self.assertFalse(vals["healthBarMinions"])
        self.assertFalse(vals["interfaceAll"])

    def test_none_mode_hides_every_bar(self):
        vals = hud.hide_values(keep_champion_bars=False)
        self.assertFalse(any(vals[k] for k in hud.BAR_FLAGS))

    def test_none_mode_restores_originals(self):
        api = FakeApi()
        with hud.hidden_hud(api, keep_champion_bars=False):
            self.assertFalse(api.state["healthBarChampions"])
        self.assertTrue(all(api.state[k] for k in hud.ALL_FLAGS))

    def test_project_hp_bars_default_and_validation(self):
        base = {"output_mode": "horizontal",
                "input_mode": "recording_only",
                "recording": "r.mp4", "music": "m.mp3",
                "aliases": "Target"}
        self.assertFalse(project_from_fields(dict(base))["hp_bars"])
        self.assertTrue(
            project_from_fields(dict(base, hp_bars=True))["hp_bars"])
        with self.assertRaises(ValueError):
            project_from_fields(dict(base, hp_bars="yes"))


if __name__ == "__main__":
    unittest.main()


class SmoothTransitionTests(unittest.TestCase):
    def test_noise_effects_never_render(self):
        from montage_studio.production_render import _effect_filters as effect_filters
        shot = {"events": [{"time": 2.0}]}
        filters = effect_filters(
            {"glitch": 0.5, "grain": 0.5}, shot, (1920, 1080))
        self.assertEqual(filters, [])

    def test_transitions_smooth_short_cuts_fix44(self):
        from montage_studio.presentation import (
            TRANSITION_CYCLE, TRANSITION_SECONDS)
        self.assertEqual(TRANSITION_CYCLE, ("fade", "dissolve"))
        self.assertLessEqual(max(TRANSITION_SECONDS.values()), 0.25)  # short cuts, no mosaic dissolve

    def test_dof_defaults_on_for_filming(self):
        from montage_studio.render_fx import MODEST_FX, FINALE_FX
        self.assertTrue(MODEST_FX["depthOfFieldEnabled"])
        self.assertGreater(FINALE_FX["depthOfFieldCircle"],
                           MODEST_FX["depthOfFieldCircle"])
