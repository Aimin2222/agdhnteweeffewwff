import unittest
from pathlib import Path
APP = Path(__file__).resolve().parents[1]
class T(unittest.TestCase):
    def test_width(self):
        vc = (APP/"montage_studio"/"video_critic.py").read_text(encoding="utf-8")
        ep = (APP/"montage_studio"/"effect_peak.py").read_text(encoding="utf-8")
        self.assertIn("width=960", vc)
        self.assertIn("width=448", ep)
if __name__ == "__main__": unittest.main()
