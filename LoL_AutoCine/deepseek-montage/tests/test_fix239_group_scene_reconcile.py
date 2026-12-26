"""fix239: montage_60 attempt1 mixed reconcile + cache key."""
import unittest
from pathlib import Path

from montage_studio import ai_director as ad


def _result():
    # kill_order positions 0,1 = kills 1,0 (reversed times
    # -> infeasible group), position 2 singleton.
    return {
        "kill_order": [1, 0, 2],
        "shot_groups": [
            {"kill_positions": [0, 1],
             "emphasis_positions": [1], "reason": "ai"},
            {"kill_positions": [2],
             "emphasis_positions": [2], "reason": "ai"},
        ],
        "edit_plan": [
            {"shot_duration_seconds": 5.0},
            {"shot_duration_seconds": 5.0},
            {"shot_duration_seconds": 5.0},
        ],
    }


KILLS = [{"time": 100.0}, {"time": 103.0}, {"time": 200.0}]


class Fix239(unittest.TestCase):
    def test_m60_mixed_infeasible_and_scene(self):
        probs = ad.group_feasibility_problems(_result(), KILLS)
        self.assertTrue(probs and all(
            p.startswith("shot_groups_infeasible")
            for p in probs))
        result, actions, remaining = \
            ad.reconcile_global_problems(
                _result(), KILLS,
                probs + ["scene_repeat3:overlap2.86s"])
        self.assertEqual(remaining, [])
        self.assertEqual(
            [g["kill_positions"]
             for g in result["shot_groups"]],
            [[0], [1], [2]])
        self.assertTrue(any("WARN accept" in a
                            for a in actions))

    def test_soft_only_warn_accept_keeps_groups(self):
        result, actions, remaining = \
            ad.reconcile_global_problems(
                _result(), KILLS,
                ["music_peak_miss:x", "scene_repeat3:y"])
        self.assertEqual(remaining, [])
        self.assertEqual(
            result["shot_groups"][0]["kill_positions"],
            [0, 1])

    def test_other_problems_untouched(self):
        probs = ["kill_orderに不足 [6]",
                 "scene_repeat3:y"]
        result, actions, remaining = \
            ad.reconcile_global_problems(
                _result(), KILLS, probs)
        self.assertEqual(remaining, probs)
        self.assertEqual(actions, [])
        self.assertEqual(
            result["shot_groups"][0]["kill_positions"],
            [0, 1])

    def test_cache_key_carries_fix238_material(self):
        src = Path(ad.__file__).read_text(encoding="utf-8")
        self.assertIn("fix238-material-v1", src)
        self.assertIn(
            "fix239-group-scene-reconcile-v1", src)


if __name__ == "__main__":
    unittest.main()
