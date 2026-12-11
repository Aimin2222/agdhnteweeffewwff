import unittest

from montage_studio.capture_bridge import choose_scene_camera, SCENE_STYLES


class GalleryCameraParamsTests(unittest.TestCase):
    def test_single_kill_uses_gallery_lolnam_smooth(self):
        style, params, _ = choose_scene_camera(
            ["kill"], 0.0, False, SCENE_STYLES)
        self.assertEqual(style, "lolnam_cinema")
        self.assertEqual(params["motion_arc"], 8.0)
        self.assertEqual(params["motion_dolly"], 2.0)
        self.assertEqual(params["motion_profile"], "smooth")
        self.assertEqual(params["intensity"], "natural")

    def test_finale_uses_gallery_lolnam_cinema(self):
        style, params, _ = choose_scene_camera(
            ["kill"], 0.0, True, SCENE_STYLES)
        self.assertEqual(style, "lolnam_cinema")
        self.assertEqual(params["motion_arc"], 14.0)
        self.assertEqual(params["motion_dolly"], 5.0)
        self.assertEqual(params["motion_profile"], "auto")
        self.assertEqual(params["intensity"], "standard")


if __name__ == "__main__":
    unittest.main()
