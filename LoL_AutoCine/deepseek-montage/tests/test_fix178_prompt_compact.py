import unittest
from montage_studio import ai_director as m
class T(unittest.TestCase):
    def test_compact_shorter(self):
        old = len(m.JANETTO_TIER1)+len(m.MOTION_TARGET_TEXT)+len(m.CAMERA_ALLOCATION_TEXT)+len(m.JANETTO_SPEC_V31_TEXT)
        new = len(m.JANETTO_TIER1_COMPACT)+len(m.MOTION_TARGET_COMPACT)+len(m.JANETTO_SPEC_COMPACT)
        self.assertLess(new, old-1500)
    def test_numbers_kept(self):
        self.assertIn("0.118", m.MOTION_TARGET_COMPACT)
        self.assertIn("2.1", m.JANETTO_SPEC_COMPACT)
if __name__ == "__main__": unittest.main()
