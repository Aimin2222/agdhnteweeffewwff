"""fix126: montage_22 global plan must be AI-fixable.

The real local model failed 3 correction retries on
kill_order_reasons structure (kill_index copy, outro/climax
roles) and a climax_time outside its chosen segment, so the
AI-required path stopped with no clip.  fix126 keeps role+reason
AI-required and no rule fallback, but: kill_index mismatch is
normalized (not a rejection), prompts show the exact shape and
the climax inequality, and the correction prompt hands back a
copyable skeleton with numeric segment bounds.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad


def _result(**kw):
    result = {
        "kill_order": [2, 0, 3, 1],
        "kill_order_reasons": [
            {"kill_index": 2, "role": "intro", "reason": "open"},
            {"kill_index": 0, "role": "build", "reason": "rise"},
            {"kill_index": 3, "role": "climax", "reason": "peak"},
            {"kill_index": 1, "role": "outro", "reason": "close"},
        ],
    }
    result.update(kw)
    return result


class KillOrderReasonsTest(unittest.TestCase):
    def test_valid_reasons_pass(self):
        self.assertEqual(
            ad.kill_order_reason_problems(_result(), 4), [])

    def test_kill_index_mismatch_is_normalized_not_rejected(self):
        rows = [dict(r, kill_index=i)
                for i, r in enumerate(
                    _result()["kill_order_reasons"])]
        result = _result(kill_order_reasons=rows)
        self.assertEqual(
            ad.kill_order_reason_problems(
                result, 4, strict_kill_index=False), [])
        normalized = ad._normalized_kill_order_reasons(
            result, result["kill_order"])
        self.assertEqual(
            [r["kill_index"] for r in normalized], [2, 0, 3, 1])

    def test_role_and_reason_still_required(self):
        rows = [dict(r) for r in _result()["kill_order_reasons"]]
        rows[1]["role"] = "bogus"
        rows[2]["reason"] = ""
        problems = ad.kill_order_reason_problems(
            _result(kill_order_reasons=rows), 4)
        self.assertIn("kill_order_reasons[1].role", problems)
        self.assertIn("kill_order_reasons[2].reason", problems)

    def test_structure_still_required(self):
        rows = [dict(r, role="build")
                for r in _result()["kill_order_reasons"]]
        problems = ad.kill_order_reason_problems(
            _result(kill_order_reasons=rows), 4)
        self.assertIn("kill_order_reasons[0].role!=intro", problems)
        self.assertIn("kill_order_reasons[-1].role!=outro", problems)
        self.assertIn("kill_order_reasons:no_climax", problems)


class CorrectionHintTest(unittest.TestCase):
    def test_skeleton_uses_previous_kill_order(self):
        hint = ad._global_correction_hint(
            {"kill_order": [2, 0, 3, 1],
             "music_start": 23.7, "music_duration": 25.0}, 4)
        self.assertIn('"kill_index": 2, "role": "intro"', hint)
        self.assertIn('"kill_index": 1, "role": "outro"', hint)
        self.assertIn("climax", hint)
        self.assertIn("23.7", hint)
        self.assertIn("48.7", hint)

    def test_hint_without_previous_result(self):
        hint = ad._global_correction_hint(None, 4)
        self.assertIn('"kill_index": 0', hint)


class PromptTest(unittest.TestCase):
    def _analysis(self):
        return {"duration": 187.3, "bpm": 130,
                "energy_curve": [0.5] * 374,
                "downbeats": [float(i) for i in range(0, 187, 2)],
                "beats": [float(i) for i in range(187)]}

    def _kills(self):
        return [{"time": 100.0 + 60 * i, "skillshot": False,
                 "multi_kill_count": 1, "killer": "a",
                 "victim": "b"} for i in range(4)]

    def test_global_prompt_shape_and_climax_inequality(self):
        prompt = ad.build_global_prompt(
            self._analysis(), self._kills(), {})
        self.assertIn("intro/build/climax/outro", prompt)
        self.assertIn(
            "music_start <= climax_time <= "
            "music_start+music_duration", prompt)
        self.assertIn("曲全体の山ではなく", prompt)


if __name__ == "__main__":
    unittest.main()
