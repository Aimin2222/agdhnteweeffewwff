import unittest
from pathlib import Path
APP = Path(__file__).resolve().parents[1]
class T(unittest.TestCase):
    def test_sheet(self):
        ep = (APP/"montage_studio"/"effect_peak.py").read_text(encoding="utf-8")
        self.assertIn("xstack=inputs=", ep)
        self.assertIn("コンタクトシート", ep)
if __name__ == "__main__": unittest.main()
