"""fix191: balance by lowering BGM, no master loudness raise.

Aimin 2026-12-23: game audio sounds small because BGM is
big; lower BGM toward game level instead of boosting game
(boost raises capture noise/crackle).  No final master
loudness adjustment; he sets playback volume himself.
"""
import sys
import types
import unittest
from pathlib import Path

try:
    from montage_studio import one_click as oc
except Exception:  # VM staging layout (stage191/)
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = Path(__file__).resolve().parents[1] / "stage191" / "one_click.py"
    _spec = importlib.util.spec_from_file_location("one_click191", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)


class Balance(unittest.TestCase):
    def test_quiet_game_lowers_bgm_never_boosts_game(self):
        # montage_43-like: game active mean -20 (after old
        # +23.5dB pre-gain), BGM mean -9
        bal = oc._game_balance(-30.0, -9.0, 0.9, 0.55)
        self.assertLessEqual(bal["game_extra_gain_db"], 0.0)
        self.assertGreater(bal["bgm_cut_db"], 1.0)
        self.assertAlmostEqual(bal["achieved_offset_db"],
                               bal["target_offset_db"], delta=0.1)
        self.assertLess(bal["achieved_offset_db"], 0.0)

    def test_very_quiet_game_cut_capped_no_boost(self):
        bal = oc._game_balance(-45.0, -9.0, 0.9, 0.55)
        self.assertLessEqual(bal["game_extra_gain_db"], 0.0)
        self.assertLessEqual(bal["bgm_cut_db"], 18.0)

    def test_loud_game_trimmed_bgm_not_lowered(self):
        bal = oc._game_balance(-12.0, -20.0, 0.9, 0.55)
        self.assertLess(bal["game_extra_gain_db"], 0.0)
        self.assertEqual(bal["bgm_cut_db"], 0.0)
        self.assertAlmostEqual(bal["achieved_offset_db"],
                               bal["target_offset_db"], delta=0.1)

    def test_unmeasurable_never_boosts(self):
        bal = oc._game_balance(None, -9.0, 0.9, 0.55)
        self.assertLessEqual(bal["game_extra_gain_db"], 0.0)

    def test_leveling_boost_capped_6db(self):
        self.assertEqual(oc._leveling_gain_db(-60.0, -45.0), 6.0)

    def test_no_loudnorm_master_raise_in_source(self):
        src = Path(oc.__file__).read_text(encoding="utf-8",
                                         errors="replace")
        self.assertNotIn("loudnorm=I=", src)


if __name__ == "__main__":
    unittest.main()
