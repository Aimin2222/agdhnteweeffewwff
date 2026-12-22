import unittest
from pathlib import Path
SRC = Path(__file__).resolve().parents[1] / "montage_studio" / "replay_film.py"
class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.s = SRC.read_text(encoding="utf-8")
    def test_no_asetrate_compression(self):
        self.assertNotIn("asetrate=", self.s)
    def test_1x_pass_exists(self):
        self.assertIn("_capture_game_audio_1x", self.s)
        self.assertIn('"pitch_preserved": True', self.s)
        self.assertIn('"speed": 1.0', self.s)
    def test_no_filming_capture(self):
        self.assertIn("no audio capture during filming", self.s)
if __name__ == "__main__": unittest.main()
