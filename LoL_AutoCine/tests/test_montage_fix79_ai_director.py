"""fix79: local Ollama AI presentation judgment (DeepSeek).

AI decides tier / LUT / punch / transition length / slow
depth only; any failure keeps the rule judgment.  No kill
text.  Synthetic plan + fake Ollama transport only.
"""
import json
import unittest

from montage_studio import production_render
from montage_studio.auto_judgment import build_auto_judgment, styles_for_plan
from montage_studio.optional_tools import (
    presentation_schema, validate_presentation_choice)
from montage_studio.presentation import validate_presentation
from tests.test_montage_optional_tools import BASE_STYLE, _plan


def _ai_choice():
    return {"shots": [
        {"shot_id": "shot-001", "tier": "quiet", "lut": "greencut",
         "transition": "dissolve", "transition_seconds": 0.08,
         "punch": 0.02, "slow_min_speed": 0.75},
        {"shot_id": "shot-002", "tier": "medium", "lut": "warm",
         "transition": "dissolve", "transition_seconds": 0.12,
         "punch": 0.06, "slow_min_speed": 0.60},
        {"shot_id": "shot-003", "tier": "hot", "lut": "sun",
         "transition": "dissolve", "transition_seconds": 0.15,
         "punch": 0.11, "slow_min_speed": 0.40},
    ]}


def _fake(payload):
    def request(method, path, body=None, timeout=10):
        if path == "/api/tags":
            return {"models": [{"name": "qwen3:4b"}]}
        return {"done": True, "model": "qwen3:4b",
                "response": json.dumps(payload)}
    return request


class Fix79AiDirectorTest(unittest.TestCase):
    def test_schema_bounds_and_no_kill_text(self):
        schema = presentation_schema(["shot-001"])
        props = schema["properties"]["shots"]["items"]["properties"]
        self.assertEqual(set(props), {
            "shot_id", "tier", "lut", "transition",
            "transition_seconds", "punch", "slow_min_speed"})
        self.assertNotIn("callout_scale", props)
        self.assertEqual(props["punch"]["maximum"], 0.11)
        self.assertEqual(
            props["transition_seconds"]["maximum"], 0.15)

    def test_validate_new_and_old_shape(self):
        ids = ["shot-001", "shot-002", "shot-003"]
        rows = validate_presentation_choice(_ai_choice(), ids)
        self.assertEqual(rows[2]["lut"], "sun")
        bad = _ai_choice()
        bad["shots"][0]["punch"] = 0.5
        self.assertIsNone(validate_presentation_choice(bad, ids))
        bad = _ai_choice()
        bad["shots"][0]["text"] = "2 KILL"
        self.assertIsNone(validate_presentation_choice(bad, ids))
        old = {"shots": [
            {"shot_id": i, "tier": "hot", "grade": "unified",
             "transition": "dissolve", "callout_scale": 1.2}
            for i in ids]}
        rows = validate_presentation_choice(old, ids)
        self.assertIsNone(rows[0]["lut"])

    def test_ai_choice_applied_to_styles(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        styles, judgment = styles_for_plan(
            plan, BASE_STYLE, effects_auto=True,
            presentation_model="qwen3:4b",
            ollama_request=_fake(_ai_choice()))
        self.assertEqual(
            judgment["ollama_presentation"]["status"], "USED")
        finale = styles["shot-003"]["presentation"]
        self.assertEqual(finale["tier"], "hot")
        self.assertEqual(finale["lut"], {"name": "sun"})
        self.assertEqual(finale["transition"]["duration"], 0.15)
        self.assertEqual(finale["impact"]["zoom"], 0.11)
        self.assertLessEqual(finale["beat_motion"]["zoom"], 0.05)
        self.assertNotIn("callout", finale)
        validate_presentation(finale)
        row = judgment["shots"][2]
        self.assertEqual(row["ai_choice"]["lut"], "sun")
        # Slow depth: AI 0.40 recorded/applied when slow runs.
        slow = finale.get("slow_judgment") or {}
        if slow.get("applied"):
            self.assertLessEqual(slow["min_speed"], 0.45)

    def test_failure_keeps_rules(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        before = [r["tier"] for r in plan["auto_judgment"]["shots"]]

        def down(method, path, body=None, timeout=10):
            raise OSError("refused")
        styles, judgment = styles_for_plan(
            plan, BASE_STYLE, effects_auto=True,
            presentation_model="qwen3:4b", ollama_request=down)
        self.assertEqual(
            judgment["ollama_presentation"]["status"], "UNAVAILABLE")
        self.assertEqual(
            [r["tier"] for r in judgment["shots"]], before)
        for style in styles.values():
            self.assertNotIn(
                "lut", style.get("presentation") or {})

    def test_ai_lut_wins_over_rule_auto(self):
        shot = _plan()["shots"][2]
        style = dict(BASE_STYLE)
        style["presentation"] = {
            "tier": "hot", "energy": 0.1, "lut": {"name": "sun"}}
        vf = production_render.effect_filter(style, shot)
        self.assertIn("lolnam_sun.cube", vf)


if __name__ == "__main__":
    unittest.main()
