"""Scene camera choice, longer kill scenes, HUD health bars."""
import unittest

from montage_studio.capture_bridge import SCENE_STYLES, choose_scene_camera
from montage_studio.hud import hide_hud, hide_values, restore_hud
from montage_studio.planner import Preferences


class SceneCameraTests(unittest.TestCase):
    def test_single_kill_uses_lolnam_smooth(self):
        style, params, reason = choose_scene_camera(
            ["kill"], 0.0, False, SCENE_STYLES)
        self.assertEqual(style, "lolnam_cinema")
        self.assertEqual(params["motion_profile"], "smooth")
        self.assertGreater(params["motion_arc"], 0)
        self.assertIn("lolnam", reason)

    def test_multikill_uses_third(self):
        style, _, reason = choose_scene_camera(
            ["kill", "kill"], 3.0, False, SCENE_STYLES)
        self.assertEqual(style, "third")
        self.assertIn("マルチキル", reason)

    def test_finale_uses_stronger_lolnam(self):
        style, params, reason = choose_scene_camera(
            ["kill"], 0.0, True, SCENE_STYLES)
        self.assertEqual(style, "lolnam_cinema")
        self.assertGreater(params["motion_arc"], 4.0)  # stronger than normal 4deg
        self.assertIn("フィナーレ", reason)

    def test_long_scene_uses_wide_top(self):
        style, _, _ = choose_scene_camera(
            ["kill"], 6.0, False, SCENE_STYLES)
        self.assertEqual(style, "cinema_top")

    def test_assist_scene_uses_third(self):
        style, _, _ = choose_scene_camera(
            ["assist"], 0.0, False, SCENE_STYLES)
        self.assertEqual(style, "third")

    def test_legacy_approval_keeps_third(self):
        style, _, reason = choose_scene_camera(
            ["kill"], 0.0, False, ["third"])
        self.assertEqual(style, "third")
        self.assertIn("未承認", reason)


class LongerShotTests(unittest.TestCase):
    def test_default_shot_is_longer(self):
        prefs = Preferences()
        self.assertGreaterEqual(prefs.pre, 2.0)
        # fix30: kill後は約1秒で次のシーンへ (post 1.6 -> 1.0).
        self.assertAlmostEqual(prefs.post, 1.0)
        # Filmed camera part before the protected kill moment
        # (-0.28s) is over a second.
        self.assertGreater(prefs.pre - 0.28, 1.0)


class FakeApi:
    def __init__(self, fail=False):
        self.state = {"interfaceAll": True, "healthBarChampions": True,
                      "interfaceMinimap": True, "selectionName": "Target"}
        self.fail = fail
        self.sent = []

    def render(self):
        return dict(self.state)

    def set_render(self, **kw):
        if self.fail:
            raise RuntimeError("api down")
        self.sent.append(kw)
        self.state.update(kw)


class HudTests(unittest.TestCase):
    def test_hide_values_keep_champion_bars_only(self):
        # fix48: HP bars default OFF; only explicit opt-in keeps
        # champion bars (1610 showed every name+HP bar).
        vals = hide_values()
        self.assertFalse(vals["healthBarChampions"])
        self.assertTrue(
            hide_values(True)["healthBarChampions"])
        self.assertFalse(vals["interfaceAll"])
        self.assertFalse(vals["interfaceMinimap"])
        self.assertFalse(vals["healthBarMinions"])
        self.assertFalse(vals["floatingText"])

    def test_hide_and_restore_round_trip(self):
        api = FakeApi()
        saved = hide_hud(api)
        self.assertFalse(api.state["interfaceAll"])
        # fix48 default OFF: champion bars hidden too.
        self.assertFalse(api.state["healthBarChampions"])
        restore_hud(api, saved)
        self.assertTrue(api.state["healthBarChampions"])
        self.assertTrue(api.state["interfaceAll"])
        self.assertTrue(api.state["interfaceMinimap"])

    def test_hide_failure_never_stops_filming(self):
        api = FakeApi(fail=True)
        self.assertEqual(hide_hud(api), {})
        restore_hud(api, {})


if __name__ == "__main__":
    unittest.main()
