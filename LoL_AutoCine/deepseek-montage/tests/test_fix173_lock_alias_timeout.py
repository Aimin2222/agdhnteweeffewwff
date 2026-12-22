"""fix173: locked film cache, JP champion aliases, VLM timeout."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import champion_dict as cd


class TestFix173(unittest.TestCase):
    def test_japanese_aliases(self):
        self.assertIsNotNone(cd.lookup_champion("アフェリオス"))
        self.assertIsNotNone(cd.lookup_champion("ジンクス"))
        self.assertEqual(len(cd.JP_ALIASES), 56)
        text = cd.champion_material_text("アフェリオス")
        self.assertIn("R=月光砲", text)

    def test_wiring_present(self):
        root = Path(__file__).resolve().parents[1]
        rf = (root / "montage_studio" / "replay_film.py"
              ).read_text(encoding="utf-8")
        self.assertIn("cache file locked", rf)
        ep = (root / "montage_studio" / "effect_peak.py"
              ).read_text(encoding="utf-8")
        self.assertIn('"effect_peak_timeout", 240', ep)


if __name__ == "__main__":
    unittest.main()
