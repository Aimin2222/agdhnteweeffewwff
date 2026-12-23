"""fix199: critic contrast/saturation as grade-stage delta.

montage_46: critic boosted 8/9 shots (contrast only) and
round-2 shot render cost 606.2s.  Delta must not change
the shot render hash (reuse) and must produce an eq filter
for the join stage.
"""
import sys
import unittest
from pathlib import Path

try:
    from montage_studio import one_click as oc
    from montage_studio import video_critic as vc
except Exception:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                           / "stage199"))
    import types
    sys.modules.setdefault("killscene", types.ModuleType(
        "killscene"))
    import one_click as oc  # noqa: E402
    import video_critic as vc  # noqa: E402


class TestFix199(unittest.TestCase):
    def test_delta_eq(self):
        self.assertEqual(oc._critic_grade_eq(None), "")
        self.assertEqual(
            oc._critic_grade_eq({"contrast": 1.0}), "")
        eq = oc._critic_grade_eq(
            {"contrast": 1.112, "saturation": 1.05})
        self.assertIn("contrast=1.1120", eq)
        self.assertIn("saturation=1.0500", eq)

    def test_feedback_stores_delta_not_mutation(self):
        plan = {"shots": [{
            "shot_id": "shot-001", "ai_tier": "hot",
            "ai_contrast": 1.07, "ai_saturation": 1.10}]}
        ev = {"shot-001": {
            "adjustments": ["increase_contrast",
                            "more_saturation"],
            "reason": "test", "vividness": 1,
             "color_harmony": 1, "motion_energy": 1}}
        plan, changed = vc.apply_critic_feedback(
            plan, ev, {}, progress=lambda *a: None)
        shot = plan["shots"][0]
        self.assertEqual(changed, 1)
        self.assertEqual(shot["ai_contrast"], 1.07)
        self.assertEqual(shot["ai_saturation"], 1.10)
        self.assertGreater(
            shot["critic_grade_delta"]["contrast"], 1.05)

    def test_hash_unchanged_by_delta(self):
        base = {"shot_id": "s", "ai_contrast": 1.07}
        boosted = dict(base, critic_grade_delta={
            "contrast": 1.112}, critic_boosted=True)
        self.assertEqual(
            oc._shot_render_hash(base, {}),
            oc._shot_render_hash(boosted, {}))


if __name__ == "__main__":
    unittest.main()
