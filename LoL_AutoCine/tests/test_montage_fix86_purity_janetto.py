import unittest
from montage_studio import production, optional_tools, presentation

class Fix86(unittest.TestCase):
    def test_replayonly_plan_excludes_unfilmed(self):
        plan={"shots":[
            {"shot_id":"shot-001","output_start":0,"output_end":300,
             "anchor_output":240},
            {"shot_id":"shot-004","output_start":300,"output_end":600,
             "anchor_output":540},
            {"shot_id":"shot-005","output_start":600,"output_end":900,
             "anchor_output":840}],
            "duration_frames":900,
            "beat_frames":[240,540,840]}
        out=production._replayonly_plan(
            plan,{"excluded_shots":["shot-004"]})
        self.assertEqual([s["shot_id"] for s in out["shots"]],
                         ["shot-001","shot-005"])
        self.assertEqual(out["shots"][1]["output_start"],300)
        self.assertEqual(out["duration_frames"],600)
        self.assertEqual(plan["duration_frames"],900)  # untouched
        self.assertEqual(out["shots"][1]["anchor_output"],540)
        self.assertEqual(out["beat_frames"],[240,540])

    def test_no_recording_fallback_in_replayonly_source(self):
        import inspect
        src=inspect.getsource(production._replayonly_captures)
        self.assertIn("excluded_unfilmed",src)
        self.assertNotIn('"source":"recording_fallback"',src)

    def test_janetto_definition_embedded(self):
        self.assertIn("one fight is one cut",
                      optional_tools.JANETTO_STYLE)
        self.assertIn("830 clips",optional_tools.JANETTO_STYLE)
        self.assertNotIn("grain",optional_tools.JANETTO_STYLE)

    def test_skill_colour_peak_raised(self):
        skill=presentation.build_impact(
            "highlight",aa_intervals=[(1.8,2.2)],
            duration_seconds=4.0)
        plain=presentation.build_impact("highlight")
        eq_skill=presentation.impact_filter_fragments(
            skill,[2.0])["eq"]
        eq_plain=presentation.impact_filter_fragments(
            plain,[2.0])["eq"]
        self.assertIn("*1.2000",eq_skill)   # raised peak cap
        self.assertIn("*1.0000",eq_plain)

    def test_ui_ai_default_and_preview_folded(self):
        import inspect
        from montage_studio import desktop
        src=inspect.getsource(desktop)
        self.assertIn('value="qwen3:4b")  # fix86',src)
        self.assertIn("_toggle_preview",src)

if __name__=="__main__":
    unittest.main()
