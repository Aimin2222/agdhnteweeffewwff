"""fix132: montage_27 global-plan failure (2026-12-21).

All 5 global attempts were rejected: neg_profile missing
5/5 (the global output format had no neg_profile line, so
the model copied the template without it), shot_groups
kill_positions carried kill candidate numbers instead of
kill_order positions (partition = shuffled permutation),
edit_plan[8].transition_in invalid on attempts 0-2.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad


def _kills(n):
    return [{"time": 10.0 * i, "killer": "k", "victim": "v"}
            for i in range(n)]


class GlobalFormatTest(unittest.TestCase):
    def test_output_format_has_neg_profile_line(self):
        p = ad.build_global_prompt(
            {"duration": 90, "bpm": 200}, _kills(9), {})
        fmt = p[p.index("# 出力形式"):]
        self.assertIn('"neg_profile": ["neg_no_shake"', fmt)
        for t in ad.NEG_TECHNIQUES:
            self.assertIn(t, fmt)

    def test_shot_groups_positions_example(self):
        p = ad.build_global_prompt(
            {"duration": 90, "bpm": 200}, _kills(9), {})
        self.assertIn("キル候補の番号", p)
        self.assertIn(str(ad._shot_groups_example(9)), p)

    def test_shot_groups_example_partitions(self):
        for n in range(0, 20):
            groups = ad._shot_groups_example(n)
            flat = [x for g in groups for x in g]
            self.assertEqual(flat, list(range(n)), n)
            for g in groups:
                self.assertEqual(
                    g, list(range(g[0], g[0] + len(g))))
                self.assertLessEqual(len(g), 4)

    def test_correction_hint_skeletons(self):
        hint = ad._global_correction_hint(
            {"kill_order": [3, 0, 4, 5, 7, 8, 2, 1, 6],
             "music_start": 0, "music_duration": 40}, 9)
        self.assertIn('"neg_profile": ["neg_no_shake"', hint)
        self.assertIn(str(ad._shot_groups_example(9)), hint)
        self.assertIn("transition_in", hint)
        self.assertIn("noneやcutは不可", hint)

    def test_cache_policy_bumped(self):
        self.assertEqual(ad.DIVERSITY_SELECTION_POLICY,
                         "fix132-global-format-v1")


if __name__ == "__main__":
    unittest.main()
