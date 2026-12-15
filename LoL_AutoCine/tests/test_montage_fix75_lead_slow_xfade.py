"""fix75: full kill lead-in, slow every kill, xfade all, LUT energy."""
import unittest
from montage_studio import planner, presentation
from montage_studio.production_render import _choose_lolnam_lut_auto, _plan_transitions

class Fix75(unittest.TestCase):
    def test_target_includes_lead(self):
        self.assertGreaterEqual(planner.target_shot_seconds(["kill"],0.5,0),3.5)
    def test_slow_quiet_applied(self):
        j=presentation.judge_slow_motion(tier="quiet",energy=0.2,motion=0.5,bpm=120,kill_count=1,pre_seconds=2.0,post_seconds=1.5,min_speed=0.75)
        self.assertTrue(j["applied"])
    def test_lut_energy(self):
        ev=[{"role":"kill"}]
        self.assertEqual(_choose_lolnam_lut_auto({},ev,0.9),"sun")
        self.assertEqual(_choose_lolnam_lut_auto({},ev,0.5),"warm")
        self.assertEqual(_choose_lolnam_lut_auto({},ev,0.1),"greencut")
    def test_xfade_every_boundary_capped(self):
        shots=[{"output_start":i*180,"output_end":i*180+180,"anchor_output":i*180+120} for i in range(3)]
        rows=[{"presentation":{"transition":{"name":"dissolve","duration":0.3}}} for _ in range(3)]
        tr=_plan_transitions({"shots":shots,"auto_judgment":{"shots":rows}})
        self.assertEqual([n for n,_ in tr],["dissolve","dissolve"])
        self.assertTrue(all(d<=0.15 for _,d in tr))
    def test_impact_flash_zoom_stronger(self):
        self.assertGreaterEqual(presentation.IMPACT_BOOSTS["hot"]["brightness_boost"],0.03)
        self.assertGreaterEqual(presentation.IMPACT_BOOSTS["hot"]["zoom"],0.07)
if __name__=="__main__":
    unittest.main()
