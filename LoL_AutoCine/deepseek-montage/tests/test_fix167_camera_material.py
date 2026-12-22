"""fix167: camera allocation material for the director AI.

Material only: role candidates, usage history, janetto
unit-shot statistics.  The program never forces a camera.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad


class TestCameraMaterial(unittest.TestCase):
    def test_static_material_is_candidates_not_rules(self):
        text = ad.CAMERA_ALLOCATION_TEXT
        self.assertIn("intro wide", text)
        self.assertIn("low-angle/orbit", text)
        self.assertIn("push-in", text)
        self.assertIn("強制なし", text)
        self.assertIn("1,706", text)

    def test_usage_history_counts(self):
        prev = [
            {"camera_preset": "orbit_right",
             "viewpoint_sequence": ["wide_establish",
                                    "push_in"]},
            {"camera_preset": "orbit_right",
             "viewpoint_sequence": ["wide_establish",
                                    "push_in"]},
            {"camera_preset": "low_angle",
             "viewpoint_sequence": ["low_angle"]},
        ]
        text = ad.camera_allocation_material(prev, 3, 9)
        self.assertIn("orbit_rightx2", text)
        self.assertIn("wide_establish->push_inx2", text)
        self.assertIn("4/9", text)
        self.assertIn("使う義務はない", text)

    def test_role_candidates_by_position(self):
        self.assertIn("導入候補",
                      ad.camera_allocation_material([], 0, 9))
        self.assertIn("山場候補",
                      ad.camera_allocation_material([], 7, 9))
        self.assertIn("フィナーレ候補",
                      ad.camera_allocation_material([], 8, 9))


if __name__ == "__main__":
    unittest.main()
