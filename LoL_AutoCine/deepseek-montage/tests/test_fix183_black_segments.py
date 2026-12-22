import unittest
from montage_studio.one_click import _classify_black_segments
class T(unittest.TestCase):
    def test_m42_shape(self):
        r=_classify_black_segments([(0,0.117),(48.317,48.667)],48.68)
        self.assertEqual(len(r["head_fade"]),1)
        self.assertEqual(len(r["tail_fade"]),1)
        self.assertEqual(r["middle"],[])
    def test_middle(self):
        r=_classify_black_segments([(10,10.4)],48.68)
        self.assertEqual(len(r["middle"]),1)
if __name__ == "__main__": unittest.main()
