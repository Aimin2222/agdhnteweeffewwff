"""fix168: base-colour numeric gap material (janetto).

Material only: measured saturation/luminance gap and
brighter/paler/white-haze candidates.  Never forced.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad


class TestBaseColorMaterial(unittest.TestCase):
    def test_numeric_gap_present(self):
        text = ad.BASE_GRADE_CANDIDATES_TEXT
        self.assertIn("0.478", text)
        self.assertIn("0.294", text)
        self.assertIn("0.34", text)
        self.assertIn("0.41", text)
        self.assertIn("+41%", text)
        self.assertIn("-29%", text)

    def test_candidates_not_forced(self):
        text = ad.BASE_GRADE_CANDIDATES_TEXT
        self.assertIn("haze", text)
        self.assertIn("無視してよい", text)
        self.assertIn("自由に選んでよい", text)
        # proposal 2 (length/scene distribution) stays out
        self.assertNotIn("24-40", text)


if __name__ == "__main__":
    unittest.main()
