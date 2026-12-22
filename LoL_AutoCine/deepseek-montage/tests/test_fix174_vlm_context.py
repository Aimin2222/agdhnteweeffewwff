"""fix174: effect-peak VLM context size."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class TestFix174(unittest.TestCase):
    def test_num_ctx_16384(self):
        root = Path(__file__).resolve().parents[1]
        ep = (root / "montage_studio" / "effect_peak.py"
              ).read_text(encoding="utf-8")
        self.assertIn("num_ctx=16384", ep)
        self.assertNotIn("num_ctx=8192", ep)


if __name__ == "__main__":
    unittest.main()
