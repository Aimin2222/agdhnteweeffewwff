"""fix171: champion/skin dictionary as AI material only."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import champion_dict as cd


class TestChampionDict(unittest.TestCase):
    def test_dictionary_coverage(self):
        self.assertGreaterEqual(len(cd.CHAMPIONS), 50)
        for name in ("Jinx", "Kai'Sa", "Ezreal", "Xayah",
                     "Aphelios", "Yasuo", "Lux"):
            self.assertIsNotNone(cd.lookup_champion(name))

    def test_lookup_normalizes(self):
        self.assertIsNotNone(cd.lookup_champion("kaisa"))
        self.assertIsNotNone(cd.lookup_champion("LeeSin"))
        self.assertIsNone(cd.lookup_champion("NotAChampion"))

    def test_material_only_relevant_entry(self):
        text = cd.champion_material_text(
            "Jinx", "PROJECT Jinx")
        self.assertIn("Jinx", text)
        self.assertIn("シアン", text)
        self.assertIn("判断はAI", text)
        self.assertIn("実測発光色が正", text)
        # whole dictionary is never injected
        self.assertNotIn("Yasuo", text)
        self.assertLess(len(text), 400)

    def test_unknown_and_empty(self):
        self.assertEqual(cd.champion_material_text(), "")
        text = cd.champion_material_text(
            "UnknownChamp", skin_id=123)
        self.assertIn("辞書未収録", text)
        self.assertIn("skinID=123", text)

    def test_skin_theme(self):
        self.assertIn("ピンク",
                      cd.skin_theme("Spirit Blossom Ahri"))
        self.assertIsNone(cd.skin_theme("Default"))

    def test_wiring_present(self):
        root = Path(__file__).resolve().parents[1]
        ad = (root / "montage_studio" / "ai_director.py"
              ).read_text(encoding="utf-8")
        self.assertIn("_champion_material_from_cfg", ad)
        self.assertIn("_CHAMPION_MATERIAL_TEXT", ad)
        ep = (root / "montage_studio" / "effect_peak.py"
              ).read_text(encoding="utf-8")
        self.assertIn('"champion_material"', ep)
        oc = (root / "montage_studio" / "one_click.py"
              ).read_text(encoding="utf-8")
        self.assertIn('"protagonist_champion"', oc)
        self.assertIn("[CHAMPION]", oc)


if __name__ == "__main__":
    unittest.main()
