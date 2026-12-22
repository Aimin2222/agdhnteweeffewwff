import unittest
from montage_studio import ai_director as m
class T(unittest.TestCase):
    def test_dominant_note(self):
        prev=[{"camera_preset":"orbit_right","viewpoint_sequence":["wide_establish","orbit_right"]}]*6
        t=m.camera_allocation_material(prev,6,9)
        self.assertIn("orbit_rightx6(100%)",t)
        self.assertIn("未使用preset",t)
        self.assertIn("候補3案",t)
    def test_empty(self):
        self.assertIn("位置=1/9",m.camera_allocation_material([],0,9))
if __name__ == "__main__": unittest.main()
