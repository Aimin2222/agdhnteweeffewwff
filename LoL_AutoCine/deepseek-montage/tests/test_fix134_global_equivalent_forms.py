"""fix134: montage_27 run 2 global-plan failure (2026-12-21).

5/5 attempts rejected.  neg_profile was present (fix132
worked) but: shot_groups were contiguous slices of the AI's
own kill_order written with kill candidate numbers
([3,0,4,5]+[7,8,2,1]+[6]), and neg_no_xfade conflicted with
transition_seconds 0.06-0.13 because the template example
declared neg_no_xfade while edit_plan showed 0.15s and no
"cut" transition existed.  Equivalent spellings of the AI's
own choices are translated; nothing is invented.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad

ORDER = [3, 0, 4, 5, 7, 8, 2, 1, 6]


def _kills(n):
    return [{"time": 10.0 * i, "killer": "k", "victim": "v"}
            for i in range(n)]


class ShotGroupsTranslationTest(unittest.TestCase):
    def test_kill_numbers_translated_to_positions(self):
        groups, problems, derived = ad.normalize_shot_groups(
            [{"kill_positions": [3, 0, 4, 5],
              "emphasis_positions": [5], "reason": "a"},
             {"kill_positions": [7, 8, 2, 1], "reason": "b"},
             {"kill_positions": [6], "reason": "c"}],
            9, kill_order=ORDER)
        self.assertEqual(problems, [])
        self.assertFalse(derived)
        self.assertEqual(
            [g["kill_positions"] for g in groups],
            [[0, 1, 2, 3], [4, 5, 6, 7], [8]])
        self.assertEqual(groups[0]["emphasis_positions"], [3])
        self.assertTrue(
            groups[0]["_translated_from_kill_numbers"])

    def test_positions_still_accepted(self):
        groups, problems, _ = ad.normalize_shot_groups(
            [{"kill_positions": [0, 1]}, {"kill_positions": [2]}],
            3, kill_order=[2, 0, 1])
        self.assertEqual(problems, [])
        self.assertEqual(
            [g["kill_positions"] for g in groups], [[0, 1], [2]])

    def test_non_equivalent_still_rejected(self):
        # Group sizes do not sum to n: still rejected.
        _g, problems, _ = ad.normalize_shot_groups(
            [{"kill_positions": [3, 0]}],
            3, kill_order=[3, 0, 2])
        self.assertTrue(problems)

    def test_missing_master_accepts_translated_groups(self):
        result = {
            "kill_order": ORDER,
            "shot_groups": [
                {"kill_positions": [3, 0, 4, 5]},
                {"kill_positions": [7, 8, 2, 1]},
                {"kill_positions": [6]}],
            "neg_profile": ["neg_no_xfade"],
            "edit_plan": [
                {"shot_duration_seconds": 4.5,
                 "pre_kill_seconds": 3.4, "cut_on": "beat",
                 "kill_on": "downbeat", "transition_in": "cut",
                 "transition_seconds": 0, "source": "replay"}
                for _ in range(9)],
        }
        missing = ad.missing_master_fields(result, 9)
        self.assertFalse(
            [m for m in missing if "shot_groups" in m], missing)
        self.assertFalse(
            [m for m in missing if "neg_" in m], missing)
        self.assertFalse(
            [m for m in missing if "transition" in m], missing)


class CutTransitionTest(unittest.TestCase):
    def test_cut_is_valid_transition(self):
        self.assertIn("cut", ad.VALID_TRANSITIONS)

    def test_prompt_teaches_neg_no_xfade_consequence(self):
        p = ad.build_global_prompt(
            {"duration": 90, "bpm": 200}, _kills(9), {})
        self.assertIn('transition_in="cut"', p)
        self.assertIn("transition_seconds=0", p)
        self.assertIn("cut|fade|", p)

    def test_correction_hint_teaches_cut(self):
        hint = ad._global_correction_hint(
            {"kill_order": ORDER, "music_start": 0,
             "music_duration": 40}, 9)
        self.assertIn('transition_in="cut"', hint)
        self.assertNotIn("cutは不可", hint)

    def test_cache_policy_bumped(self):
        self.assertEqual(
            ad.DIVERSITY_SELECTION_POLICY,
            "fix134-global-equivalent-forms-v1")


if __name__ == "__main__":
    unittest.main()


class NegNoXfadeReconcileTest(unittest.TestCase):
    def _result(self, secs):
        return {
            "kill_order": ORDER,
            "neg_profile": ["neg_no_xfade"],
            "edit_plan": [
                {"shot_duration_seconds": 4.5,
                 "pre_kill_seconds": 3.4, "cut_on": "beat",
                 "kill_on": "downbeat",
                 "transition_in": "fade",
                 "transition_seconds": secs,
                 "source": "replay"} for _ in range(9)],
        }

    def test_seconds_not_rejected_under_declaration(self):
        problems = ad.neg_global_problems(self._result(0.11), 9)
        self.assertEqual(problems, [])

    def test_execution_is_hard_cut(self):
        _i, edit, _o = ad.validate_edit_output_plan(
            self._result(0.11), 9, 90.0)
        self.assertTrue(edit)
        for e in edit:
            self.assertEqual(e["transition_in"], "cut")
            self.assertEqual(e["transition_seconds"], 0.0)


class ShotGroupsSizesTest(unittest.TestCase):
    def test_mixed_spelling_translated_by_sizes(self):
        groups, problems, _ = ad.normalize_shot_groups(
            [{"kill_positions": [0, 1, 2]},
             {"kill_positions": [4, 7, 8]},
             {"kill_positions": [3, 5, 6]}],
            9, kill_order=[1, 2, 4, 7, 8, 5, 0, 3, 6])
        self.assertEqual(problems, [])
        self.assertEqual(
            [g["kill_positions"] for g in groups],
            [[0, 1, 2], [3, 4, 5], [6, 7, 8]])
        self.assertTrue(
            groups[0]["_translated_from_group_sizes"])

    def test_sizes_not_summing_still_rejected(self):
        _g, problems, _ = ad.normalize_shot_groups(
            [{"kill_positions": [0, 1, 2]},
             {"kill_positions": [4, 7]}],
            9, kill_order=list(range(9)))
        self.assertTrue(problems)
