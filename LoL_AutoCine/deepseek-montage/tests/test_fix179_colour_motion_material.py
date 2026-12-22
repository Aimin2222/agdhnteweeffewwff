import unittest
from montage_studio import ai_director as m
class T(unittest.TestCase):
    def test_m42_numbers(self):
        self.assertIn("montage_42", m.BASE_GRADE_CANDIDATES_TEXT)
        self.assertIn("0.467", m.BASE_GRADE_CANDIDATES_TEXT)
        self.assertIn("0.050", m.MOTION_TARGET_TEXT)
    def test_candidates(self):
        for k in ("haze","sun","greencut","warm"):
            self.assertIn(k, m.BASE_GRADE_CANDIDATES_TEXT)
if __name__ == "__main__": unittest.main()
