import unittest
from pathlib import Path
APP = Path(__file__).resolve().parents[1]
class T(unittest.TestCase):
    def test_no_progress_arg(self):
        s = (APP/"montage_studio"/"one_click.py").read_text(encoding="utf-8")
        self.assertNotIn('_tag}.webm",\n                        progress)', s)
if __name__ == "__main__": unittest.main()
