# -*- coding: utf-8 -*-
"""Auto-read of the open replay + one-button full-auto creation.

Run: python3 -m unittest tests.test_roast_auto_replay
"""
import sys
import unittest
from pathlib import Path

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))
sys.path.insert(0, str(_APP.parent / "LoL_AutoCine"))


class AutoReplayActionTest(unittest.TestCase):
    def test_not_running_gives_guidance(self):
        from roast_app.desktop import auto_replay_action, AUTO_NONE_MESSAGE
        for found in (None, {}, {"running": False,
                                 "rofl_path": "C:/x/最新.rofl",
                                 "basis": "latest_rofl"}):
            action, message = auto_replay_action(found)
            self.assertEqual(action, "none")
            self.assertEqual(message, AUTO_NONE_MESSAGE)
            self.assertIn("リプレイを開いて", message)

    def test_running_with_game_id(self):
        from roast_app.desktop import auto_replay_action
        action, basis = auto_replay_action(
            {"running": True, "rofl_path": "C:/x/a.rofl",
             "basis": "lcu_game_id"})
        self.assertEqual(action, "load")
        self.assertIn("試合ID", basis)

    def test_running_without_file_still_loads(self):
        from roast_app.desktop import auto_replay_action
        action, _basis = auto_replay_action(
            {"running": True, "rofl_path": None, "basis": None})
        self.assertEqual(action, "load")


class AutoFlowWiringTest(unittest.TestCase):
    def test_auto_and_create_exist(self):
        from roast_app.desktop import RoastMaterialApp
        for name in ("auto_load_replay", "start_create", "choose_rofl"):
            self.assertTrue(callable(getattr(RoastMaterialApp, name)), name)

    def test_source_uses_detect_and_startup_auto(self):
        src = (_APP / "roast_app" / "desktop.py").read_text(
            encoding="utf-8")
        self.assertIn("detect_current_replay", src)
        self.assertIn("after(300, self.auto_load_replay)", src)
        # 全自動: スキャン→撮影を同じワーカーで連鎖
        self.assertIn("scan_match(", src)
        self.assertIn("produce_material(", src)
        self.assertIn("default_output_dir", src)


if __name__ == "__main__":
    unittest.main()
