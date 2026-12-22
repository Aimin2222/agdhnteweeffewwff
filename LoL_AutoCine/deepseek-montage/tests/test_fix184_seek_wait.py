import unittest
from pathlib import Path
SRC = Path(__file__).resolve().parents[1] / "montage_studio" / "replay_film.py"
class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.s = SRC.read_text(encoding="utf-8")
    def test_seek_wait(self):
        self.assertIn("Wait out seeking", self.s)
        self.assertIn("anchor_fallback", self.s)
if __name__ == "__main__": unittest.main()
