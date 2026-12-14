# -*- coding: utf-8 -*-
"""Roast material app GUI wiring + independence guard.

The app is standalone: no montage-app imports anywhere.
Run: python3 -m unittest tests.test_roast_desktop
"""
import sys
import unittest
from pathlib import Path

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))


class DesktopWiringTest(unittest.TestCase):
    def test_gui_class_and_steps_exist(self):
        from roast_app.desktop import RoastMaterialApp, main
        for name in ("auto_load_replay", "on_player", "start_scan",
                     "choose_output", "start_create", "start_produce",
                     "start_test_create",
                     "poll"):
            self.assertTrue(callable(getattr(RoastMaterialApp, name)), name)
        self.assertTrue(callable(main))

    def test_test_button_wired(self):
        src = (_APP / "roast_app" / "desktop.py").read_text(
            encoding="utf-8")
        self.assertIn("テスト：1場面だけ作成", src)
        self.assertIn("test_mode=True", src)
        self.assertIn("test_mode=test_mode", src)

    def test_launcher_exists_and_is_standalone(self):
        bat = (_APP / "START_ROAST_MATERIAL.bat").read_text(
            encoding="utf-8")
        self.assertIn("python -m roast_app", bat)
        self.assertNotIn("LoL_AutoCine", bat)

    def test_no_montage_imports_anywhere(self):
        for path in (_APP / "roast_app").glob("*.py"):
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("montage_studio", src, path.name)
            self.assertNotIn("from core", src, path.name)
            self.assertNotIn("import core", src, path.name)
            self.assertNotIn("LoL_AutoCine", src, path.name)


if __name__ == "__main__":
    unittest.main()
