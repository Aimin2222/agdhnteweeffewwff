"""fix175: film grace fail-fast scales with duration."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class TestFix175(unittest.TestCase):
    def test_threshold_scaled(self):
        root = Path(__file__).resolve().parents[1]
        rf = (root / "montage_studio" / "replay_film.py"
              ).read_text(encoding="utf-8")
        self.assertIn(
            "_failfast_s = max(12.0, min(45.0, "
            "(end - start) * 3.0))", rf)


if __name__ == "__main__":
    unittest.main()
