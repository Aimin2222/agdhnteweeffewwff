# -*- coding: utf-8 -*-
"""Roast material app GUI wiring + montage separation guard.

Run: python3 -m unittest tests.test_roast_desktop
"""
import sys
import unittest
from pathlib import Path

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))
sys.path.insert(0, str(_APP.parent / "LoL_AutoCine"))


class DesktopWiringTest(unittest.TestCase):
    def test_gui_class_and_steps_exist(self):
        from roast_app.desktop import RoastMaterialApp, main
        for name in ("choose_rofl", "on_player", "start_scan",
                     "choose_output", "start_produce", "poll"):
            self.assertTrue(callable(getattr(RoastMaterialApp, name)), name)
        self.assertTrue(callable(main))

    def test_launcher_exists(self):
        bat = (_APP / "START_ROAST_MATERIAL.bat").read_text(
            encoding="utf-8")
        self.assertIn("python -m roast_app", bat)

    def test_montage_side_has_no_roast_code(self):
        montage = _APP.parent / "LoL_AutoCine" / "montage_studio"
        self.assertFalse((montage / "roast_material.py").exists())
        desktop = (montage / "desktop.py").read_text(encoding="utf-8")
        self.assertNotIn("roast", desktop.lower())
        self.assertNotIn("酷評", desktop)


if __name__ == "__main__":
    unittest.main()
