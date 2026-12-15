import os, unittest
from unittest import mock
from montage_studio import planner, capture_bridge, render_fx
from montage_studio.game_recording import recording_variants, external_capture_allowed
from montage_studio.live_capture import conventional_fallback_allowed
from montage_studio.production_render import apply_cinema_bars, effect_filter

class Fix72(unittest.TestCase):
    def test_external_opt_in_only(self):
        self.assertFalse(external_capture_allowed({}))
        self.assertTrue(external_capture_allowed({"MONTAGE_ALLOW_EXTERNAL_CAPTURE":"1"}))
        self.assertFalse(any(v.get("external_capture") for v in recording_variants({})))
        self.assertTrue(any(v.get("external_capture") for v in recording_variants({"MONTAGE_ALLOW_EXTERNAL_CAPTURE":"1"})))
    def test_conventional_fallback_opt_in_only(self):
        self.assertFalse(conventional_fallback_allowed({}))
        self.assertTrue(conventional_fallback_allowed({"MONTAGE_ALLOW_CONVENTIONAL_FALLBACK":"1"}))
    def test_lead_defaults(self):
        self.assertEqual((planner.STANDARD_PRE_SECONDS, planner.STANDARD_POST_SECONDS),(2.0,1.5))
        self.assertEqual(planner.calculate_shot_interval(10.0),(8.0,11.5))
        self.assertEqual(planner.calculate_shot_interval(1.0),(0.0,2.5))
        p=planner.Preferences(); self.assertEqual((p.pre,p.post),(2.0,1.5))
    def test_finale_push_in(self):
        f=capture_bridge._FINALE_PARAMS
        self.assertEqual((f["motion_arc"],f["motion_dolly"],f["third_dist"],f["third_elev"]),(15.0,6.0,950.0,35.0))
    def test_finale_fx(self):
        self.assertGreater(render_fx.FINALE_FX["depthFogIntensity"],0.12)
    def test_cinema_bars_opening_only(self):
        self.assertIn("drawbox",apply_cinema_bars("null",(1920,1080)))
        shot={"output_start":0,"output_end":180,"anchor_output":90,"events":[]}
        with mock.patch.dict(os.environ,{"MONTAGE_LOLNAM_LUT_AUTO":"0"}):
            vf=effect_filter({"style":"clean","grade":0.3,"accent":0.0},shot)
            shot2=dict(shot,output_start=180,output_end=360,anchor_output=270)
            vf2=effect_filter({"style":"clean","grade":0.3,"accent":0.0},shot2)
        self.assertIn("drawbox=x=0:y=0",vf); self.assertNotIn("drawbox=x=0:y=0",vf2)
if __name__=="__main__": unittest.main()
