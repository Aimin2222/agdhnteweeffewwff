"""fix82: beat phase, skillshot emphasis, beat pulse (DeepSeek).

Adapted, not copied: no kill/SKILLSHOT text, no step flashes, no
film grain; xfade cap 0.15s unchanged.  Synthetic only.
"""
import os
import unittest
from unittest import mock

from montage_studio.presentation import (
    beat_phase_seconds, build_presentation, impact_filter_fragments)
from montage_studio.production_render import (
    DISSOLVE_MAX_SECONDS, _beat_pulse_parts, _plan_transitions)

SHOT = {"output_start": 600, "output_end": 600 + 360,
        "anchor_output": 600 + 240,
        "events": [{"role": "kill", "output_frame": 600 + 240}]}
ROW = {"tier": "medium", "energy": 0.6, "index": 0, "bpm": 120.0}
# Beats every 0.5s starting at frame 15 (phase 0.25s at anchor).
BEATS = [15 + 30 * i for i in range(40)]


class Fix82BeatSkillTest(unittest.TestCase):
    def test_true_beat_phase(self):
        # Anchor frame 840; preceding beat 825 -> 0.25s phase.
        self.assertEqual(beat_phase_seconds(BEATS, 840, 0.5), 0.25)
        self.assertEqual(beat_phase_seconds(BEATS, 825, 0.5), 0.0)
        self.assertIsNone(beat_phase_seconds((), 840, 0.5))
        self.assertIsNone(beat_phase_seconds(BEATS, 840, None))
        pres = build_presentation(dict(SHOT), dict(ROW),
                                  beat_frames=BEATS)
        self.assertEqual(pres["beat_motion"]["phase"], 0.25)
        self.assertEqual(pres["beat_motion"]["period"], 0.5)

    def test_skill_action_lifts_impact_and_deepens_slow(self):
        plain = build_presentation(dict(SHOT), dict(ROW),
                                   beat_frames=BEATS)
        skill = build_presentation(
            dict(SHOT), dict(ROW), beat_frames=BEATS,
            aa_intervals=[(3.6, 4.0)])
        self.assertGreater(skill["impact"]["saturation_boost"],
                           plain["impact"]["saturation_boost"])
        self.assertTrue(skill["impact"]["aa_moments"])
        if skill["slow_judgment"]["applied"]:
            self.assertLessEqual(
                skill["slow_judgment"]["min_speed"], 0.50)
        frag = impact_filter_fragments(
            skill["impact"], event_times=[4.0])
        self.assertIn("rgbashift", frag["chroma"])
        self.assertNotIn("drawtext", str(frag))

    def test_beat_pulse_smooth_strong_beats_only(self):
        plan = {"duration_frames": 1800,
                "strong_beat_frames": [60, 90, 180, 9999, -5, "x"]}
        parts, label = _beat_pulse_parts("xv2", plan)
        self.assertEqual(label, "vpulse")
        self.assertEqual(len(parts), 1)
        # 90 is within min gap of 60; 9999/-5/str dropped.
        self.assertEqual(parts[0].count("cos("), 2)
        self.assertIn("eq=brightness='0.0200*", parts[0])
        self.assertNotIn("rgbashift", parts[0])
        with mock.patch.dict(os.environ,
                             {"MONTAGE_BEAT_PULSE": "0"}):
            self.assertEqual(_beat_pulse_parts("xv2", plan),
                             ([], "xv2"))
        self.assertEqual(_beat_pulse_parts("xv2", {}), ([], "xv2"))

    def test_xfade_cap_unchanged(self):
        self.assertEqual(DISSOLVE_MAX_SECONDS, 0.15)
        plan = {"shots": [
                    {"output_start": 0, "output_end": 360,
                     "anchor_output": 240},
                    {"output_start": 360, "output_end": 720,
                     "anchor_output": 600}],
                "auto_judgment": {"shots": [
                    {"presentation": {"transition": {
                        "name": "dissolve", "duration": 0.35}}},
                    {"is_final": True, "presentation": {}}]}}
        transitions = _plan_transitions(plan)
        self.assertLessEqual(transitions[0][1], 0.15)


if __name__ == "__main__":
    unittest.main()
