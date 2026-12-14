# -*- coding: utf-8 -*-
"""Auto-read of the open replay + one-button full-auto creation.

Run: python3 -m unittest tests.test_roast_auto_replay
"""
import sys
import unittest
from pathlib import Path

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))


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

    def test_running_loads(self):
        from roast_app.desktop import auto_replay_action
        action, basis = auto_replay_action(
            {"running": True, "length": 3600.0})
        self.assertEqual(action, "load")
        self.assertIn("開いているリプレイ", basis)


class AutoFlowWiringTest(unittest.TestCase):
    def test_auto_and_create_exist(self):
        from roast_app.desktop import RoastMaterialApp
        for name in ("auto_load_replay", "start_create"):
            self.assertTrue(callable(getattr(RoastMaterialApp, name)), name)

    def test_source_uses_detect_and_startup_auto(self):
        src = (_APP / "roast_app" / "desktop.py").read_text(
            encoding="utf-8")
        self.assertIn("detect_open_replay", src)
        self.assertIn("after(300, self.auto_load_replay)", src)
        # 全自動: スキャン→撮影を同じワーカーで連鎖
        self.assertIn("scan_match(", src)
        self.assertIn("produce_material(", src)
        self.assertIn("default_output_dir", src)


if __name__ == "__main__":
    unittest.main()
