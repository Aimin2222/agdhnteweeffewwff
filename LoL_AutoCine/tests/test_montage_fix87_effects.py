"""fix87: bloom / colour / flash / shake / zoom breath.

DeepSeek案を適応: step flash・常時CA・100Hz shake・文字・
グレインは不採用。全部滑らかな包絡の中で強める。
"""
import unittest

from montage_studio.optional_tools import (
    presentation_schema, validate_presentation_choice)
from montage_studio.presentation import (
    build_presentation, impact_envelope_expression,
    impact_filter_fragments, validate_presentation)
from montage_studio.production_render import _beat_pulse_parts

SHOT = {"output_start": 600, "output_end": 600 + 360,
        "anchor_output": 600 + 240,
        "events": [{"role": "kill", "output_frame": 600 + 240}]}
ROW = {"tier": "hot", "energy": 0.8, "index": 0, "bpm": 120.0}
BEATS = [15 + 30 * i for i in range(40)]


class Fix87EffectsTest(unittest.TestCase):
    def test_ai_schema_and_validation(self):
        schema = presentation_schema(["shot-001"])
        props = schema["properties"]["shots"]["items"]["properties"]
        self.assertEqual(props["bloom_opacity"]["maximum"], 0.30)
        self.assertEqual(props["shake"]["maximum"], 1.5)
        self.assertEqual(props["flash_brightness"]["maximum"], 0.65)
        row = {"shot_id": "shot-001", "tier": "hot", "lut": "sun",
               "transition": "dissolve", "transition_seconds": 0.12,
               "punch": 0.10, "slow_min_speed": 0.45,
               "camera_preset": "push_in", "bloom_opacity": 0.28,
               "shake": 1.4, "flash_brightness": 0.60}
        out = validate_presentation_choice(
            {"shots": [row]}, ["shot-001"])
        self.assertEqual(out[0]["bloom_opacity"], 0.28)
        self.assertEqual(out[0]["shake"], 1.4)
        bad = dict(row, shake=9.0)
        self.assertIsNone(validate_presentation_choice(
            {"shots": [bad]}, ["shot-001"]))
        # Old fix81 shape still readable with None defaults.
        old = {k: v for k, v in row.items() if k not in (
            "bloom_opacity", "shake", "flash_brightness")}
        out = validate_presentation_choice(
            {"shots": [old]}, ["shot-001"])
        self.assertIsNone(out[0]["shake"])

    def test_ai_effects_reach_presentation_smoothly(self):
        plain = build_presentation(dict(SHOT), dict(ROW),
                                   beat_frames=BEATS)
        ai = build_presentation(
            dict(SHOT), dict(ROW), beat_frames=BEATS,
            ai_bloom_opacity=0.28, ai_shake=1.4,
            ai_flash_brightness=0.60)
        self.assertGreater(ai["glow"]["base"], plain["glow"]["base"])
        self.assertGreater(ai["glow"]["kill_boost"],
                           plain["glow"]["kill_boost"])
        self.assertEqual(ai["shake"]["scale"], 1.4)
        self.assertGreater(ai["impact"]["brightness_boost"],
                           plain["impact"]["brightness_boost"])
        self.assertLessEqual(ai["impact"]["brightness_boost"], 0.10)
        validate_presentation(ai)  # shake key accepted
        frag = impact_filter_fragments(ai["impact"],
                                       event_times=[4.0])
        self.assertNotIn("drawtext", str(frag))
        self.assertNotIn("noise=", str(frag))

    def test_rule_shake_and_stronger_peak(self):
        pres = build_presentation(dict(SHOT), dict(ROW),
                                  beat_frames=BEATS)
        self.assertEqual(pres["shake"]["scale"], 1.1)  # hot rule
        self.assertGreaterEqual(
            pres["impact"]["saturation_boost"], 0.50)
        self.assertGreaterEqual(
            pres["impact"]["brightness_boost"], 0.06)

    def test_beat_breath_smooth_no_step(self):
        plan = {"duration_frames": 1800,
                "strong_beat_frames": [60, 180, 300]}
        parts, label = _beat_pulse_parts(
            "xv2", plan, size=(1920, 1080))
        self.assertEqual(label, "vpulse")
        self.assertIn("saturation='1+0.10*", parts[0])
        self.assertIn("scale=w='1920*(1+0.0080*", parts[0])
        self.assertIn("crop=1920:1080", parts[0])
        self.assertNotIn("zoompan", parts[0])
        self.assertNotIn("rgbashift", parts[0])
        # Nested max only (FFmpeg max is 2-arg).
        self.assertIn("max(max(", parts[0])

    def test_envelope_nested_max(self):
        env = impact_envelope_expression(
            [(1.0, 0.3, 1.0), (2.0, 0.3, 1.0), (3.0, 0.3, 0.75)])
        self.assertTrue(env.startswith("max(max("))


if __name__ == "__main__":
    unittest.main()
