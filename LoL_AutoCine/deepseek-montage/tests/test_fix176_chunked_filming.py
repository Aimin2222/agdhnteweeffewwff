"""fix176: chunked filming for long segments."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class TestFix176(unittest.TestCase):
    def test_chunking_present(self):
        root = Path(__file__).resolve().parents[1]
        rf = (root / "montage_studio" / "replay_film.py"
              ).read_text(encoding="utf-8")
        self.assertIn("[FILM-CHUNK]", rf)
        self.assertIn("def _film_shot_once", rf)
        self.assertIn("_k[\"t\"] = float(_k[\"t\"]) - _off", rf)


if __name__ == "__main__":
    unittest.main()
