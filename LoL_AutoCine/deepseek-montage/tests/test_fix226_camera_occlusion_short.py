"""fix226: closer camera, occlusion material, shorter shots,
fixed colour base (montage_57 verdict)."""
import inspect
import unittest
from pathlib import Path

from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import replay_film as rf


class Fix226Tests(unittest.TestCase):
    def test_close_floor_below_wide_floor(self):
        self.assertLess(
            rf.two_shot_distance(600.0, 0.0, close_up=True),
            rf.two_shot_distance(600.0, 0.0))
        src = Path(inspect.getfile(rf)).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn("float(_occ) >= 15.0", src)
        self.assertIn("float(_dm) <= 0.95", src)

    def test_prompt_material(self):
        kills = [{"time": 100.0, "skillshot": True,
                  "multi_kill_count": 1, "killer": "A",
                  "victim": "B"}]
        gp = {"kill_order": [0], "mood": "x",
              "edit_plan": [{}], "neg_profile": [],
              "finale_style": "pull_back"}
        p = ad.build_shot_prompt(gp, kills, 0, [])
        self.assertIn("fix226", p)
        self.assertIn("占有15%以上", p)
        self.assertIn("木・壁が前景を塞ぐ", p)
        self.assertIn("3.8-5.0秒", p)
        self.assertLessEqual(ad.estimate_tokens(p), 5000)

    def test_short_shot_cap(self):
        src = Path(inspect.getfile(oc)).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn(
            "_cap = 12.5 if len(_grp) > 1 else 6.5", src)

    def test_colour_base_clamp(self):
        src = Path(inspect.getfile(oc)).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn("0.90, 1.25, 1.0)  # fix226", src)


if __name__ == "__main__":
    unittest.main()
