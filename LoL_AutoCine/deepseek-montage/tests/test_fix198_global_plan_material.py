"""fix198: global-plan first-attempt material.

montage_44/45/46 attempt 1 died on shot_groups_infeasible
(span 7.3s needs >=10.1s allocated, AI gave 8.5-9.5s) and
climax_time outside segment.  Material now states required
sums; correction hint names exact numbers.
"""
import sys
import unittest
from pathlib import Path

try:
    from montage_studio import ai_director as ad
except Exception:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                           / "stage198"))
    import ai_director as ad  # noqa: E402

KILLS = [{"time": 100.0}, {"time": 107.3}, {"time": 300.0}]


class TestFix198(unittest.TestCase):
    def test_candidate_material_states_required_sum(self):
        m = ad.group_candidate_material(KILLS)
        self.assertIn("[0,1]", m)
        self.assertIn("間隔7.3秒", m)
        self.assertIn("合計10.1秒以上", m)
        self.assertNotIn("[1,2]", m)

    def test_prompt_contains_material(self):
        prompt = ad.build_global_prompt(
            {"duration": 300.0, "bpm": 120.0}, KILLS, {})
        self.assertIn("合計10.1秒以上", prompt)

    def test_correction_hint_names_numbers(self):
        result = {
            "kill_order": [0, 1, 2],
            "shot_groups": [
                {"kill_positions": [0, 1]},
                {"kill_positions": [2]}],
            "edit_plan": [
                {"shot_duration_seconds": 4.5},
                {"shot_duration_seconds": 4.0},
                {"shot_duration_seconds": 5.0}],
            "music_start": 39.3, "music_duration": 51.3,
            "_kills_for_hint": KILLS,
        }
        hint = ad._global_correction_hint(result, 3)
        self.assertIn("allocated8.5s<span7.3s+2.8", hint)
        self.assertIn("group_pairsから外して", hint)
        self.assertIn("39.3〜90.6秒", hint)


if __name__ == "__main__":
    unittest.main()
