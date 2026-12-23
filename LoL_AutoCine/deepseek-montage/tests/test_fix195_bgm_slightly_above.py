"""fix195: BGM only slightly louder than game audio.

Aimin 2026-12-23: BGM may be much smaller, only slightly
above game.  Target game mean = BGM mean -2dB, achieved
by lowering BGM, never boosting game, no ducking.
"""
import sys, types, unittest
from pathlib import Path
try:
    from montage_studio import one_click as oc
except Exception:
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = (Path(__file__).resolve().parents[1]
            / "stage195" / "one_click.py")
    _spec = importlib.util.spec_from_file_location(
        "one_click195", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)

class Balance195(unittest.TestCase):
    def test_target_two_db_below_bgm(self):
        bal = oc._game_balance(-30.0, -9.0, 0.9, 0.55)
        self.assertAlmostEqual(bal["target_offset_db"], -2.0,
                               delta=0.51)
        self.assertLessEqual(bal["game_extra_gain_db"], 0.0)
        self.assertGreater(bal["bgm_cut_db"], 1.0)
        self.assertAlmostEqual(bal["achieved_offset_db"],
                               bal["target_offset_db"],
                               delta=0.1)
        # BGM still larger, but only slightly
        self.assertLess(bal["achieved_offset_db"], 0.0)
        self.assertGreater(bal["achieved_offset_db"], -3.0)

if __name__ == "__main__":
    unittest.main()

class Balance195Cap(unittest.TestCase):
    def test_montage45_levels_reach_target(self):
        # montage_45 measured: game -40.2, bgm -9.0,
        # achieved was -9.36dB at the old 18dB cut cap
        bal = oc._game_balance(-40.2, -9.0, 0.84, 0.54)
        self.assertAlmostEqual(bal["achieved_offset_db"],
                               bal["target_offset_db"],
                               delta=0.1)
        self.assertGreater(bal["bgm_cut_db"], 18.0)
